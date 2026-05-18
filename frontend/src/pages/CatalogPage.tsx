import { useMutation, useQueries, useQuery } from "@tanstack/react-query";
import {
  Alert,
  Button,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Space,
  Table,
  Typography,
  message,
} from "antd";
import axios from "axios";
import { formatAxiosError } from "../utils/formatAxiosError";
import { apiUrl } from "../utils/apiUrl";
import type { ReactNode } from "react";
import { useEffect, useMemo, useState } from "react";

const STATUS_OPTS = [
  "全部",
  "PENDING",
  "DOWNLOADING",
  "COMPLETED",
  "FAILED",
  "INGESTING",
  "INGESTED",
  "INGEST_FAILED",
  "SKIPPED",
];

type CatRow = {
  id: number;
  dataset_name: string;
  file_name: string;
  s3_path: string;
  file_size_gb: number;
  storage_protocol: string;
  download_status: string;
};

type CatalogListQuery = Record<string, unknown>;

function buildCatalogSearchPayload(
  v: Record<string, unknown>,
  pathAnchor: string,
  pathParts: string[],
  page: number,
  pageSize: number,
): CatalogListQuery {
  return {
    q: v.q || "",
    dataset: v.dataset || "全部",
    protocol: v.protocol || "全部",
    status: v.status || "全部",
    file_kw: v.file_kw || "",
    min_bytes: v.min_bytes || 0,
    max_bytes: v.max_bytes || 0,
    path_prefix: v.path_prefix || "",
    path_anchor_ds: pathAnchor || null,
    path_parts: pathParts,
    page,
    page_size: pageSize,
  };
}

export default function CatalogPage() {
  const [form] = Form.useForm();
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(50);
  const [listQuery, setListQuery] = useState<CatalogListQuery | null>(null);
  const [preview, setPreview] = useState<{ id: number; title: string } | null>(null);
  const [previewBody, setPreviewBody] = useState<ReactNode>(null);

  const [pathAnchor, setPathAnchor] = useState<string>("");
  const [pathParts, setPathParts] = useState<string[]>([]);

  const namesQ = useQuery({
    queryKey: ["catalog-names"],
    queryFn: async () => (await axios.get<{ names: string[] }>("/api/catalog/dataset-names")).data.names,
  });

  const segQueries = useQueries({
    queries: [1, 2, 3, 4, 5, 6].map((level) => ({
      queryKey: ["path-seg", pathAnchor, level, pathParts.slice(0, level - 1).join("|")],
      queryFn: async () =>
        (
          await axios.get<{ segments: string[] }>("/api/catalog/path-segments", {
            params: {
              level,
              parents: pathParts.slice(0, level - 1).join(","),
              path_anchor_ds: pathAnchor || undefined,
            },
          })
        ).data.segments,
      enabled: level === 1 || pathParts.length >= level - 1,
      staleTime: 30_000,
    })),
  });

  const catalogQ = useQuery({
    queryKey: ["catalog-search", listQuery],
    queryFn: async ({ signal }) =>
      (await axios.post<{ total: number; items: CatRow[] }>("/api/catalog/search", listQuery!, { signal })).data,
    enabled: listQuery !== null,
  });

  const presignMut = useMutation({
    mutationFn: async ({ id, ttl }: { id: number; ttl: number }) =>
      (await axios.post<{ url: string }>(`/api/assets/${id}/presign`, { ttl_sec: ttl })).data,
  });

  const datasetOptions = useMemo(() => ["全部", ...(namesQ.data || [])], [namesQ.data]);

  useEffect(() => {
    const v = form.getFieldsValue();
    setListQuery(buildCatalogSearchPayload(v, pathAnchor, pathParts, 1, pageSize));
  }, []);

  const runSearch = (p: number, ps: number) => {
    const v = form.getFieldsValue();
    setPage(p);
    setPageSize(ps);
    setListQuery(buildCatalogSearchPayload(v, pathAnchor, pathParts, p, ps));
  };

  const onPaginationChange = (p: number, ps: number) => {
    if (p === page && ps === pageSize) return;
    runSearch(p, ps);
  };

  const rows = catalogQ.data?.items ?? [];
  const total = catalogQ.data?.total ?? 0;

  const errMsg = (e: unknown) => formatAxiosError(e);

  const openPreview = async (r: CatRow) => {
    setPreview({ id: r.id, title: r.file_name });
    setPreviewBody("加载中…");
    try {
      const res = await axios.get(`/api/catalog/assets/${r.id}/preview`, {
        responseType: "arraybuffer",
        validateStatus: () => true,
      });
      const ct = String(res.headers["content-type"] || "");
      if (res.status >= 400) {
        const txt = new TextDecoder().decode(res.data);
        setPreviewBody(<pre style={{ whiteSpace: "pre-wrap" }}>{txt}</pre>);
        return;
      }
      if (ct.startsWith("image/")) {
        const blob = new Blob([res.data], { type: ct });
        const url = URL.createObjectURL(blob);
        setPreviewBody(<img alt="" style={{ maxWidth: "100%" }} src={url} />);
      } else {
        const txt = new TextDecoder().decode(res.data);
        try {
          const j = JSON.parse(txt);
          setPreviewBody(<pre style={{ whiteSpace: "pre-wrap" }}>{JSON.stringify(j, null, 2)}</pre>);
        } catch {
          setPreviewBody(<pre style={{ whiteSpace: "pre-wrap" }}>{txt}</pre>);
        }
      }
    } catch (e) {
      setPreviewBody(<Typography.Text type="danger">{formatAxiosError(e)}</Typography.Text>);
    }
  };

  return (
    <Space direction="vertical" size="large" style={{ width: "100%" }}>
      <Typography.Title level={3}>数据资产检索</Typography.Title>
      {namesQ.isError ? <Alert type="error" message="数据集下拉加载失败" description={errMsg(namesQ.error)} showIcon /> : null}
      {catalogQ.isError ? (
        <Alert type="error" message="检索请求失败" description={errMsg(catalogQ.error)} showIcon />
      ) : null}
      <Space wrap align="start">
        <Typography.Text>路径 · 限定数据集</Typography.Text>
        <Select
          style={{ width: 220 }}
          value={pathAnchor || undefined}
          placeholder="(不限)"
          allowClear
          options={(namesQ.data || []).map((n) => ({ label: n, value: n }))}
          onChange={(v) => {
            setPathAnchor(v || "");
            setPathParts([]);
          }}
        />
      </Space>
      {[0, 1, 2, 3, 4, 5].map((idx) => {
        const level = idx + 1;
        const segs = segQueries[idx].data || [];
        if (level > 1 && pathParts.length < level - 1) return null;
        if (level > 1 && !segQueries[idx].isFetched && !segQueries[idx].isLoading) return null;
        return (
          <Space key={level} style={{ display: "flex", width: "100%" }} align="center">
            <Typography.Text style={{ width: 120 }}>第{level}段</Typography.Text>
            <Select
              style={{ flex: 1, maxWidth: 480 }}
              placeholder={segQueries[idx].isLoading ? "加载…" : "(不限)"}
              allowClear
              loading={segQueries[idx].isLoading}
              options={segs.map((s) => ({ label: s, value: s }))}
              value={pathParts[idx] || undefined}
              onChange={(v) => {
                if (!v) setPathParts((p) => p.slice(0, idx));
                else setPathParts((p) => [...p.slice(0, idx), v]);
              }}
            />
          </Space>
        );
      })}

      <Form
        form={form}
        layout="vertical"
        initialValues={{
          q: "",
          dataset: "全部",
          protocol: "全部",
          status: "全部",
          file_kw: "",
          min_bytes: 0,
          max_bytes: 0,
          path_prefix: "",
        }}
        onFinish={() => {
          runSearch(1, pageSize);
        }}
      >
        <Space wrap style={{ width: "100%" }}>
          <Form.Item name="q" label="全文查询">
            <Input style={{ width: 220 }} placeholder="file_name / URI / metadata" />
          </Form.Item>
          <Form.Item name="dataset" label="数据集">
            <Select style={{ width: 200 }} options={datasetOptions.map((d) => ({ label: d, value: d }))} />
          </Form.Item>
          <Form.Item name="protocol" label="协议">
            <Select
              style={{ width: 120 }}
              options={["全部", "cephfs", "s3"].map((x) => ({ label: x, value: x }))}
            />
          </Form.Item>
          <Form.Item name="status" label="状态">
            <Select style={{ width: 160 }} options={STATUS_OPTS.map((x) => ({ label: x, value: x }))} />
          </Form.Item>
          <Form.Item name="file_kw" label="文件名包含">
            <Input style={{ width: 180 }} />
          </Form.Item>
          <Form.Item name="min_bytes" label="最小字节">
            <InputNumber min={0} style={{ width: 140 }} />
          </Form.Item>
          <Form.Item name="max_bytes" label="最大字节(0不限)">
            <InputNumber min={0} style={{ width: 140 }} />
          </Form.Item>
        </Space>
        <Form.Item name="path_prefix" label="路径前缀 file_name LIKE">
          <Input style={{ maxWidth: 560 }} placeholder="例如 RoboTwin/beat_block_hammer/demo_clean/" />
        </Form.Item>
        <Form.Item>
          <Button type="primary" htmlType="submit" loading={catalogQ.isFetching}>
            查询
          </Button>
        </Form.Item>
      </Form>

      <Typography.Text>
        共 <Typography.Text strong>{total}</Typography.Text> 条（分页）
      </Typography.Text>

      <Table<CatRow>
        rowKey="id"
        loading={catalogQ.isFetching}
        dataSource={rows}
        pagination={{
          current: page,
          pageSize,
          total,
          showSizeChanger: true,
          onChange: onPaginationChange,
        }}
        locale={{
          emptyText:
            catalogQ.isFetching || namesQ.isLoading ? "加载中…" : total === 0 ? "暂无资产记录" : "无匹配行",
        }}
        scroll={{ x: 900 }}
        columns={[
          { title: "id", dataIndex: "id", width: 80 },
          { title: "dataset", dataIndex: "dataset_name", width: 140 },
          { title: "file_name", dataIndex: "file_name", ellipsis: true },
          { title: "GB", dataIndex: "file_size_gb", width: 100 },
          { title: "协议", dataIndex: "storage_protocol", width: 90 },
          { title: "状态", dataIndex: "download_status", width: 110 },
          {
            title: "操作",
            width: 200,
            render: (_, r) => (
              <Space>
                <Button size="small" onClick={() => void openPreview(r)}>
                  预览
                </Button>
                {r.storage_protocol === "s3" ? (
                  <Button
                    size="small"
                    onClick={async () => {
                      try {
                        const d = await presignMut.mutateAsync({ id: r.id, ttl: 3600 });
                        void navigator.clipboard.writeText(d.url);
                        message.success("已复制预签名 URL");
                      } catch (e) {
                        message.error(String(e));
                      }
                    }}
                  >
                    预签名
                  </Button>
                ) : null}
                {r.storage_protocol === "cephfs" ? (
                  <Button
                    size="small"
                    href={apiUrl(`api/assets/${r.id}/cephfs-download`)}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    下载
                  </Button>
                ) : null}
              </Space>
            ),
          },
        ]}
      />

      <Modal title={preview?.title} open={Boolean(preview)} width={720} footer={null} onCancel={() => setPreview(null)}>
        {previewBody}
      </Modal>
    </Space>
  );
}
