import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

const importPort = process.env.IMPORT_SERVER_PORT ?? "9002";
const bffPort = process.env.BFF_PORT ?? "9003";

if (importPort === bffPort) {
  console.warn(
    `[midplatform-vite] IMPORT_SERVER_PORT 与 BFF_PORT 均为 ${importPort}，` +
      "请修正：否则 /import 与 /api 会打到同一服务，出现 /import/healthz、/api/overview 等 404。",
  );
}

/**
 * 开发 `npm run dev` 与 `npm run preview` 共用。
 * - 端口：`BFF_PORT` / `IMPORT_SERVER_PORT`（见 `frontend/.env.example`；一键启动会向子进程写入）。
 * - Import 健康检查使用专用路径（见下），**不**走 `/import/*`，避免误把请求代理到 BFF 时 /import/healthz 恒 404。
 */
const midplatformProxy: Record<string, object> = {
  // 仅用于顶栏 Import 状态：固定转发到 Import Server 根路径 /healthz（与业务前缀 /import 解耦）
  "/.midplatform/import-healthz": {
    target: `http://127.0.0.1:${importPort}`,
    changeOrigin: true,
    rewrite: () => "/healthz",
  },
  "/import": { target: `http://127.0.0.1:${importPort}`, changeOrigin: true },
  "/upload": { target: `http://127.0.0.1:${importPort}`, changeOrigin: true },
  "/api": { target: `http://127.0.0.1:${bffPort}`, changeOrigin: true },
};

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: { ...midplatformProxy },
  },
  preview: {
    proxy: { ...midplatformProxy },
  },
});
