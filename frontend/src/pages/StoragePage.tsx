import { useMutation, useQuery } from "@tanstack/react-query";
import { Alert, Button, Card, Input, InputNumber, Space, Typography, message } from "antd";
import axios from "axios";
import { useState } from "react";
import { formatAxiosError } from "../utils/formatAxiosError";

export default function StoragePage() {
  const [prefix, setPrefix] = useState("");
  const [maxObjects, setMaxObjects] = useState(20000);
  const [scanResult, setScanResult] = useState<unknown>(null);

  const pingQ = useQuery({
    queryKey: ["rgw-ping"],
    queryFn: async () => (await axios.get("/api/storage/rgw/ping")).data as { ok: boolean; endpoint?: string; error?: string },
  });

  const headQ = useQuery({
    queryKey: ["rgw-head"],
    queryFn: async () => (await axios.get("/api/storage/rgw/head")).data as {
      ok: boolean;
      endpoint?: string;
      bucket?: string;
      error?: string | null;
    },
  });

  const diskQ = useQuery({
    queryKey: ["overview-disk"],
    queryFn: async () => (await axios.get("/api/overview/cephfs-disk")).data,
  });

  const scanMut = useMutation({
    mutationFn: async () =>
      (
        await axios.post("/api/storage/rgw/bucket-scan", {
          bucket: "",
          prefix,
          max_objects: maxObjects,
        })
      ).data,
    onSuccess: (data) => {
      setScanResult(data);
      message.success("扫描完成");
    },
    onError: (e: unknown) => message.error(formatAxiosError(e)),
  });

  return (
    <Space direction="vertical" size="large" style={{ width: "100%" }}>
      <Typography.Title level={3}>存储池状态（RGW / CephFS）</Typography.Title>
      <Card title="CephFS 挂载">
        <pre style={{ whiteSpace: "pre-wrap" }}>{JSON.stringify(diskQ.data, null, 2)}</pre>
      </Card>
      <Card title="RGW 连通性">
        {pingQ.data?.ok ? (
          <Typography.Text>可连接：{pingQ.data.endpoint}</Typography.Text>
        ) : (
          <Alert type="warning" message={pingQ.data?.error || pingQ.error?.message || "未知错误"} />
        )}
      </Card>
      <Card title="HeadBucket">
        <pre style={{ whiteSpace: "pre-wrap" }}>{JSON.stringify(headQ.data, null, 2)}</pre>
      </Card>
      <Card title="扫描桶用量（ListObjects 累加，可能较慢）">
        <Space wrap align="start">
          <Space direction="vertical">
            <Input style={{ width: 280 }} value={prefix} onChange={(e) => setPrefix(e.target.value)} placeholder="对象前缀（可选）" />
          </Space>
          <Space direction="vertical">
            <InputNumber
              min={0}
              max={500000}
              style={{ width: 200 }}
              value={maxObjects}
              onChange={(v) => setMaxObjects(Number(v) || 0)}
              placeholder="最多枚举对象数，0=不限"
            />
          </Space>
          <Button type="primary" style={{ marginTop: 22 }} loading={scanMut.isPending} onClick={() => scanMut.mutate()}>
            扫描桶并汇总
          </Button>
        </Space>
        {scanResult ? (
          <pre style={{ marginTop: 12, maxHeight: 480, overflow: "auto" }}>{JSON.stringify(scanResult, null, 2)}</pre>
        ) : null}
      </Card>
    </Space>
  );
}
