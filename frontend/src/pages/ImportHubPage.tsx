import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Button,
  Collapse,
  Drawer,
  Form,
  Input,
  InputNumber,
  Progress,
  Select,
  Space,
  Table,
  Typography,
  message,
} from "antd";
import axios from "axios";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { formatAxiosError } from "../utils/formatAxiosError";
import CephfsChunkUpload from "../components/CephfsChunkUpload";
import LogConsole from "../components/LogConsole";
import PathBrowser from "../components/PathBrowser";

const DRAFT_KEY = "midplatform.importDraft.v1";

type ImportTaskRow = {
  task_id: string;
  status: string;
  storage_protocol: string;
  last_error?: string;
  total_items: number;
  total_bytes: number;
  completed_items: number;
  completed_bytes: number;
  updated_at?: string;
};

type LogRow = { id: number; level: string; message: string; created_at: string };

type PublicCfg = {
  import_browser_default?: string;
  cephfs_download_base_url?: string;
};

async function fetchTasks(): Promise<ImportTaskRow[]> {
  const { data } = await axios.get<ImportTaskRow[]>("/import/tasks", { params: { limit: 50 } });
  return data;
}

async function fetchLogs(taskId: string): Promise<LogRow[]> {
  const { data } = await axios.get<LogRow[]>(`/import/tasks/${encodeURIComponent(taskId)}/logs`, {
    params: { limit: 500, after_id: 0 },
  });
  return data;
}

export default function ImportHubPage() {
  const qc = useQueryClient();
  const [open, setOpen] = useState(false);
  const [activeTaskId, setActiveTaskId] = useState<string | null>(null);
  const [form] = Form.useForm();
  const saveTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [syncToken, setSyncToken] = useState(() => crypto.randomUUID().replace(/-/g, ""));

  const cfgQ = useQuery({
    queryKey: ["public-config"],
    queryFn: async () => (await axios.get<PublicCfg>("/api/config/public")).data,
  });

  const datasetWatch = Form.useWatch("dataset_name", form);

  const tasksQuery = useQuery({
    queryKey: ["import-tasks"],
    queryFn: fetchTasks,
    refetchInterval: (q) => {
      const rows = q.state.data as ImportTaskRow[] | undefined;
      const busy = rows?.some((r) => r.status === "RUNNING" || r.status === "PENDING");
      return busy ? 4000 : false;
    },
  });

  const logsQuery = useQuery({
    queryKey: ["import-logs", activeTaskId],
    queryFn: () => fetchLogs(activeTaskId!),
    enabled: Boolean(activeTaskId) && open,
  });

  const sseAfterId = useMemo(() => {
    const rows = logsQuery.data ?? [];
    if (!rows.length) return 0;
    return Math.max(...rows.map((r) => r.id));
  }, [logsQuery.data]);

  useEffect(() => {
    try {
      const raw = localStorage.getItem(DRAFT_KEY);
      if (!raw) return;
      const parsed = JSON.parse(raw) as Record<string, unknown>;
      form.setFieldsValue(parsed);
    } catch {
      /* ignore */
    }
  }, [form]);

  const persistDraft = useCallback(() => {
    if (saveTimer.current) clearTimeout(saveTimer.current);
    saveTimer.current = setTimeout(() => {
      try {
        const v = form.getFieldsValue();
        localStorage.setItem(DRAFT_KEY, JSON.stringify(v));
      } catch {
        /* ignore */
      }
    }, 400);
  }, [form]);

  const mergeDirectPaths = async () => {
    try {
      const { data } = await axios.get<{ paths?: string[] }>(
        `/import/browser-upload/session/${encodeURIComponent(syncToken)}`,
      );
      const paths = data.paths || [];
      if (!paths.length) {
        message.warning("本次拉取路径列表为空");
        return;
      }
      const cur = String(form.getFieldValue("sourcesText") || "");
      const set = new Set([...cur.split("\n").map((s) => s.trim()).filter(Boolean), ...paths]);
      form.setFieldsValue({ sourcesText: [...set].join("\n") });
      setSyncToken(crypto.randomUUID().replace(/-/g, ""));
      message.success(`已合并 ${paths.length} 条路径`);
    } catch (e) {
      message.error(formatAxiosError(e));
    }
  };

  const reconcileMut = useMutation({
    mutationFn: async (root: string) => (await axios.post("/api/ingest/reconcile-cephfs", { cephfs_root: root })).data,
    onSuccess: (d) => message.success(`对账完成：${JSON.stringify(d)}`),
    onError: (e) => message.error(formatAxiosError(e)),
  });

  const createMut = useMutation({
    mutationFn: async (payload: {
      dataset_name: string;
      sources: string[];
      storage_protocol: string;
      concurrency: number;
    }) => {
      const { data } = await axios.post<{ task_id: string }>("/import/tasks", payload);
      return data;
    },
    onSuccess: (data) => {
      message.success(`已创建任务 ${data.task_id}`);
      void qc.invalidateQueries({ queryKey: ["import-tasks"] });
    },
    onError: (e: unknown) => {
      message.error(formatAxiosError(e));
    },
  });

  const onCreate = async () => {
    const v = await form.validateFields();
    const lines = String(v.sourcesText || "")
      .split("\n")
      .map((s: string) => s.trim())
      .filter(Boolean);
    if (!lines.length) {
      message.warning("请至少填写一行服务器绝对路径，或通过直传/路径浏览追加");
      return;
    }
    createMut.mutate({
      dataset_name: String(v.dataset_name || "local_import").trim() || "local_import",
      sources: lines,
      storage_protocol: String(v.storage_protocol || "auto"),
      concurrency: Number(v.concurrency ?? 2),
    });
  };

  const activeRow = tasksQuery.data?.find((r) => r.task_id === activeTaskId);

  const defaultBrowserCwd = cfgQ.data?.import_browser_default || "/home/ubuntu/cephfs/Robotdata";

  return (
    <Space direction="vertical" size="large" style={{ width: "100%" }}>
      <Typography.Title level={4} style={{ marginTop: 0 }}>
        本地路径导入（Import Server）
      </Typography.Title>

      <Alert
        type="info"
        showIcon
        message="草稿自动保存"
        description="表单内容会防抖写入 localStorage；任务进度以 task_id 为准。直传与路径浏览与 Streamlit 看板等价。"
      />

      <Collapse
        defaultActiveKey={["path", "up"]}
        items={[
          {
            key: "path",
            label: "选择路径（服务器侧）",
            children: (
              <PathBrowser
                initialCwd={defaultBrowserCwd}
                onAppendPaths={(paths) => {
                  const cur = String(form.getFieldValue("sourcesText") || "");
                  const set = new Set([...cur.split("\n").map((s) => s.trim()).filter(Boolean), ...paths]);
                  form.setFieldsValue({ sourcesText: [...set].join("\n") });
                  persistDraft();
                }}
              />
            ),
          },
          {
            key: "up",
            label: "浏览器直传 CephFS（分片 PUT）",
            children: (
              <CephfsChunkUpload
                key={syncToken}
                syncToken={syncToken}
                defaultDataset={String(datasetWatch || "local_import")}
                onMergeRequest={() => void mergeDirectPaths()}
              />
            ),
          },
        ]}
      />

      <Form
        form={form}
        layout="vertical"
        initialValues={{
          dataset_name: "local_import",
          storage_protocol: "auto",
          concurrency: 2,
          sourcesText: "",
        }}
        onValuesChange={() => persistDraft()}
        style={{ maxWidth: 720 }}
      >
        <Form.Item name="dataset_name" label="dataset_name" rules={[{ required: true }]}>
          <Input placeholder="local_import" />
        </Form.Item>
        <Form.Item name="storage_protocol" label="协议">
          <Select
            options={[
              { value: "auto", label: "auto" },
              { value: "cephfs", label: "cephfs" },
              { value: "s3", label: "s3" },
            ]}
          />
        </Form.Item>
        <Form.Item name="concurrency" label="并发">
          <InputNumber min={1} max={64} style={{ width: "100%" }} />
        </Form.Item>
        <Form.Item name="sourcesText" label="待导入路径（每行一条绝对路径）">
          <Input.TextArea rows={8} placeholder="/home/ubuntu/cephfs/Robotdata/..." />
        </Form.Item>
        <Form.Item>
          <Space>
            <Button type="primary" onClick={() => void onCreate()} loading={createMut.isPending}>
              创建并启动任务
            </Button>
            <Button
              onClick={() => {
                localStorage.removeItem(DRAFT_KEY);
                form.resetFields();
                message.success("已清除草稿");
              }}
            >
              清除草稿
            </Button>
          </Space>
        </Form.Item>
      </Form>

      <Typography.Title level={5}>登记与磁盘对账</Typography.Title>
      <Button onClick={() => reconcileMut.mutate("")} loading={reconcileMut.isPending}>
        刷新对账：删除磁盘已不存在的登记
      </Button>

      <Typography.Title level={5}>最近任务</Typography.Title>
      <Table<ImportTaskRow>
        rowKey="task_id"
        loading={tasksQuery.isLoading}
        dataSource={tasksQuery.data ?? []}
        pagination={false}
        columns={[
          { title: "task_id", dataIndex: "task_id", width: 180, ellipsis: true },
          { title: "状态", dataIndex: "status", width: 100 },
          { title: "协议", dataIndex: "storage_protocol", width: 80 },
          {
            title: "进度",
            render: (_, r) => (
              <Progress
                percent={r.total_items ? Math.round((100 * r.completed_items) / r.total_items) : 0}
                size="small"
                status={r.status === "FAILED" ? "exception" : "active"}
              />
            ),
          },
          {
            title: "操作",
            width: 220,
            render: (_, r) => (
              <Space size="small" wrap>
                <Button
                  type="link"
                  size="small"
                  onClick={() => {
                    setActiveTaskId(r.task_id);
                    setOpen(true);
                  }}
                >
                  详情/日志
                </Button>
                {r.status !== "COMPLETED" && r.status !== "CANCELED" ? (
                  <Button
                    type="link"
                    size="small"
                    onClick={async () => {
                      await axios.post(`/import/tasks/${encodeURIComponent(r.task_id)}/resume`);
                      message.success("已触发恢复");
                      void qc.invalidateQueries({ queryKey: ["import-tasks"] });
                    }}
                  >
                    恢复
                  </Button>
                ) : null}
                {r.status !== "COMPLETED" && r.status !== "CANCELED" ? (
                  <Button
                    type="link"
                    size="small"
                    danger
                    onClick={async () => {
                      await axios.post(`/import/tasks/${encodeURIComponent(r.task_id)}/cancel`);
                      message.success("已取消");
                      void qc.invalidateQueries({ queryKey: ["import-tasks"] });
                    }}
                  >
                    取消
                  </Button>
                ) : null}
              </Space>
            ),
          },
        ]}
      />

      <Drawer
        title={activeTaskId ? `任务 ${activeTaskId}` : "任务"}
        width={720}
        open={open}
        onClose={() => setOpen(false)}
        destroyOnClose
      >
        {activeRow ? (
          <Space direction="vertical" size="middle" style={{ width: "100%" }}>
            <Typography.Text>状态：{activeRow.status}</Typography.Text>
            {activeRow.last_error ? (
              <Alert
                type="error"
                message="last_error"
                description={
                  typeof activeRow.last_error === "string"
                    ? activeRow.last_error
                    : JSON.stringify(activeRow.last_error)
                }
                showIcon
              />
            ) : null}
            <div
              style={{
                maxHeight: 200,
                overflow: "auto",
                background: "#fafafa",
                padding: 8,
                fontSize: 12,
                fontFamily: "monospace",
              }}
            >
              {(logsQuery.data ?? []).map((l) => (
                <div key={l.id}>
                  [{l.level}] {l.message}
                </div>
              ))}
            </div>
            {activeTaskId ? <LogConsole taskId={activeTaskId} afterId={sseAfterId} /> : null}
          </Space>
        ) : null}
      </Drawer>
    </Space>
  );
}
