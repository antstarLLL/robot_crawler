import { Layout, Menu, Typography } from "antd";
import { useState } from "react";
import CatalogPage from "./pages/CatalogPage";
import IngestPage from "./pages/IngestPage";
import OverviewPage from "./pages/OverviewPage";
import StoragePage from "./pages/StoragePage";

type Key = "overview" | "catalog" | "ingest" | "storage";

export default function MidplatformShell() {
  const [key, setKey] = useState<Key>("overview");

  return (
    <Layout style={{ minHeight: "100vh" }}>
      <Layout.Sider breakpoint="lg" collapsedWidth={0} theme="dark" width={230}>
        <div style={{ padding: 16 }}>
          <Typography.Title level={4} style={{ color: "#fff", margin: 0 }}>
            具身数据中台
          </Typography.Title>
        </div>
        <Menu
          theme="dark"
          mode="inline"
          selectedKeys={[key]}
          items={[
            { key: "overview", label: "总览仪表盘" },
            { key: "catalog", label: "数据资产检索" },
            { key: "ingest", label: "自动化入库" },
            { key: "storage", label: "存储池状态" },
          ]}
          onClick={({ key: k }) => setKey(k as Key)}
        />
      </Layout.Sider>
      <Layout>
        <Layout.Content style={{ margin: 24 }}>
          {key === "overview" ? <OverviewPage /> : null}
          {key === "catalog" ? <CatalogPage /> : null}
          {key === "ingest" ? <IngestPage /> : null}
          {key === "storage" ? <StoragePage /> : null}
        </Layout.Content>
      </Layout>
    </Layout>
  );
}
