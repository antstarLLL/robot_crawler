import { useQuery } from "@tanstack/react-query";
import { Alert, Card, Col, Empty, Row, Space, Statistic, Table, Typography } from "antd";
import { Pie } from "@ant-design/plots";
import axios from "axios";
import { formatAxiosError } from "../utils/formatAxiosError";

type Summary = { file_count: number; dataset_count: number; total_bytes: number; total_gb: number };
type DsRow = { dataset_name: string; file_count: number; total_size_bytes: number; total_size_gb: number };

function formatBytesTooltip(v: unknown): string {
  const n = typeof v === "number" ? v : Number(v);
  if (!Number.isFinite(n) || n < 0) return String(v ?? "—");
  const gb = n / 1024 ** 3;
  if (gb >= 1) return `${gb.toFixed(3)} GiB`;
  const mb = n / 1024 ** 2;
  if (mb >= 1) return `${mb.toFixed(2)} MiB`;
  const kb = n / 1024;
  if (kb >= 1) return `${kb.toFixed(1)} KiB`;
  return `${Math.round(n)} B`;
}

export default function OverviewPage() {
  const sumQ = useQuery({
    queryKey: ["overview-summary"],
    queryFn: async () => (await axios.get<Summary>("/api/overview/summary")).data,
  });
  const dsQ = useQuery({
    queryKey: ["overview-datasets"],
    queryFn: async () => (await axios.get<{ items: DsRow[] }>("/api/overview/datasets")).data,
  });
  const diskQ = useQuery({
    queryKey: ["overview-disk"],
    queryFn: async () => (await axios.get("/api/overview/cephfs-disk")).data as {
      ok: boolean;
      path?: string;
      used_ratio?: number;
      total_human?: string;
      used_human?: string;
      free_human?: string;
      error?: string;
    },
  });

  const items = dsQ.data?.items ?? [];
  const pieData = items.slice(0, 24).map((r) => ({
    type: r.dataset_name,
    value: Math.max(0, Number(r.total_size_bytes) || 0),
  }));
  const pieSum = pieData.reduce((s, p) => s + p.value, 0);
  const pieRenderable = pieData.length > 0 && pieSum > 0;

  const errMsg = (e: unknown) => formatAxiosError(e);

  return (
    <Space direction="vertical" size="large" style={{ width: "100%" }}>
      <Typography.Title level={3}>总览仪表盘</Typography.Title>
      {sumQ.isError ? <Alert type="error" message="总览指标加载失败" description={errMsg(sumQ.error)} showIcon /> : null}
      {dsQ.isError ? <Alert type="error" message="数据集聚合加载失败" description={errMsg(dsQ.error)} showIcon /> : null}
      {diskQ.isError ? <Alert type="error" message="挂载容量加载失败" description={errMsg(diskQ.error)} showIcon /> : null}
      <Row gutter={16}>
        <Col span={8}>
          <Card>
            <Statistic title="资产文件数" value={sumQ.data?.file_count ?? "—"} loading={sumQ.isLoading} />
          </Card>
        </Col>
        <Col span={8}>
          <Card>
            <Statistic title="数据集数量" value={sumQ.data?.dataset_count ?? "—"} loading={sumQ.isLoading} />
          </Card>
        </Col>
        <Col span={8}>
          <Card>
            <Statistic
              title="总大小 (GiB)"
              value={sumQ.data?.total_gb ?? "—"}
              precision={4}
              loading={sumQ.isLoading}
            />
          </Card>
        </Col>
      </Row>
      <Card title="CephFS 挂载容量（客户端 disk_usage 口径）" loading={diskQ.isLoading}>
        {diskQ.data?.ok ? (
          <Space direction="vertical">
            <Typography.Text code>{diskQ.data.path}</Typography.Text>
            <Typography.Text>
              总 {diskQ.data.total_human} · 已用 {diskQ.data.used_human} · 剩余 {diskQ.data.free_human} · 占用率{" "}
              {((diskQ.data.used_ratio || 0) * 100).toFixed(1)}%
            </Typography.Text>
          </Space>
        ) : diskQ.isLoading ? null : (
          <Typography.Text type="warning">{diskQ.data?.error || "无法读取（检查 CEPHFS_ROOT 与目录权限）"}</Typography.Text>
        )}
      </Card>
      <Card title="数据集级总览（按总大小）">
        {!dsQ.isLoading && !dsQ.isError && items.length === 0 ? <Empty description="暂无数据" /> : null}
        {pieRenderable ? (
          <Pie
            data={pieData}
            angleField="value"
            colorField="type"
            radius={0.9}
            innerRadius={0.45}
            label={false}
            legend={{ position: "right" }}
            height={360}
            tooltip={{
              title: { field: "type" },
              items: [
                {
                  name: "总大小",
                  field: "value",
                  valueFormatter: (x: unknown) => formatBytesTooltip(x),
                },
              ],
            }}
          />
        ) : null}
        <Table<DsRow>
          style={{ marginTop: 16 }}
          size="small"
          rowKey="dataset_name"
          loading={dsQ.isLoading}
          dataSource={items}
          locale={{ emptyText: "暂无数据" }}
          pagination={{ pageSize: 15 }}
          columns={[
            { title: "dataset_name", dataIndex: "dataset_name" },
            { title: "文件数", dataIndex: "file_count" },
            { title: "总大小 (GiB)", dataIndex: "total_size_gb" },
          ]}
        />
      </Card>
    </Space>
  );
}
