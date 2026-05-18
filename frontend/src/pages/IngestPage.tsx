import { useMutation } from "@tanstack/react-query";
import { Alert, Button, Input, Space, Tabs, Typography, message } from "antd";
import axios from "axios";
import { useState } from "react";
import { formatAxiosError } from "../utils/formatAxiosError";
import ImportHubPage from "./ImportHubPage";

export default function IngestPage() {
  const scanMut = useMutation({
    mutationFn: async (payload: { cephfs_root: string; prefix: string; dataset_name_override: string }) =>
      axios.post("/api/ingest/cephfs-scan", payload, { timeout: 3_600_000 }),
    onSuccess: (res) => {
      message.success(`扫描完成：${JSON.stringify(res.data)}`);
    },
    onError: (e) => message.error(formatAxiosError(e)),
  });

  return (
    <Tabs
      defaultActiveKey="ceph"
      items={[
        {
          key: "ceph",
          label: "从 CephFS 扫描落库",
          children: (
            <CephScanForm
              onSubmit={(v) =>
                scanMut.mutate({
                  cephfs_root: v.cephfs_root,
                  prefix: v.prefix,
                  dataset_name_override: v.fixed_name,
                })
              }
              loading={scanMut.isPending}
            />
          ),
        },
        {
          key: "hf",
          label: "Hugging Face（占位）",
          children: (
            <Alert
              type="info"
              showIcon
              message="HF 导入会调用项目内的 ingestion 逻辑（后续在统一 DB 层实现）。"
              description="当前建议仍通过 Gradio/CLI 步骤 1 信息增强 + 入队下载。"
            />
          ),
        },
        {
          key: "local",
          label: "本地路径导入（Import Server）",
          children: <ImportHubPage />,
        },
      ]}
    />
  );
}

function CephScanForm({
  onSubmit,
  loading,
}: {
  onSubmit: (v: { cephfs_root: string; prefix: string; fixed_name: string }) => void;
  loading: boolean;
}) {
  const [cephfs_root, setRoot] = useState("/mnt/cephfs_data");
  const [prefix, setPrefix] = useState("");
  const [fixed_name, setFixed] = useState("");

  return (
    <Space direction="vertical" style={{ maxWidth: 640 }} size="middle">
      <Typography.Title level={4}>从 CephFS 扫描落库</Typography.Title>
      <div>
        <Typography.Text>CephFS 挂载根</Typography.Text>
        <Input value={cephfs_root} onChange={(e) => setRoot(e.target.value)} />
      </div>
      <div>
        <Typography.Text>子目录前缀（可选）</Typography.Text>
        <Input value={prefix} onChange={(e) => setPrefix(e.target.value)} />
      </div>
      <div>
        <Typography.Text>固定 dataset_name（可选）</Typography.Text>
        <Input value={fixed_name} onChange={(e) => setFixed(e.target.value)} />
      </div>
      <Button type="primary" loading={loading} onClick={() => onSubmit({ cephfs_root, prefix, fixed_name })}>
        开始扫描并落库
      </Button>
    </Space>
  );
}
