# 具身数据中台：React（Ant Design）+ FastAPI 完整改造方案

本文在「Streamlit → React + FastAPI」总体迁移路线之上，纳入 **实时日志流、类型安全闭环、数据预览、状态恢复、并发与线程池** 五项补充，作为设计与实现的单一事实来源（当前仓库已按本方案 **分阶段落地骨架与关键接口**）。

---

## 1. 目标与范围

| 维度 | 目标 |
|------|------|
| 体验 | 可路由 SPA、表格分页、复杂导入表单、原生级文件/文件夹选择、失败可解释 |
| 架构 | **BFF（数据中台 API）** + **Import Server（既有）** + **CephFS 下载服务（既有）**；可选保留 Streamlit 过渡期 |
| 数据 | PostgreSQL `datasets_catalog` / `import_tasks` / `import_task_logs` 等与现网一致 |

---

## 2. 总体架构

```mermaid
flowchart TB
  subgraph browser [浏览器]
    SPA[React + Ant Design]
    LS[localStorage 草稿]
    SPA <--> LS
  end
  subgraph services [服务端]
    BFF[Dashboard BFF FastAPI]
    IMP[Import Server FastAPI]
    DL[CephFS Download Server]
  end
  SPA -->|JSON / SSE| BFF
  SPA -->|导入 REST / SSE 日志| IMP
  SPA -->|可选 直链下载| DL
  BFF --> PG[(PostgreSQL)]
  BFF -->|读文件预览| CephFS[(CephFS 挂载)]
  IMP --> PG
  IMP --> CephFS
  IMP --> S3[(RGW S3)]
```

- **Import Server**：创建/恢复导入任务、路径校验、分片直传、**任务结构化日志**（写入 `import_task_logs`，而非子进程原始 stdout）。
- **BFF**：资产预览（按 URI/后缀读本地挂载）、与 PG 的只读查询扩展、统一 CORS/鉴权占位。
- **前端**：TanStack Query 轮询任务状态；**EventSource** 订阅日志 SSE；**ansi_up** 渲染带 ANSI 的 `message`；**localStorage** 保存导入表单草稿。

---

## 3. 补充点 1：实时日志流（Log Streaming）

### 3.1 现状与约束

- 导入执行在 `ImportManager` 的 **后台线程** 中，关键步骤通过 `_log(task_id, level, message)` 写入 **`import_task_logs`**。
- 因此「实时」来源是 **数据库追加行**，不是未捕获的子进程 pipe；若未来要 **100% 原始 stdout/stderr**，需在 worker 外层再包一层 `subprocess` 或 `logging.Handler` 统一灌入同一日志表或旁路文件。

### 3.2 方案

1. **增量查询**：`GET /import/tasks/{task_id}/logs?after_id=<last_id>` 仅返回 `id > after_id` 的行，按 `id` 升序，避免全量重拉。
2. **SSE**：`GET /import/tasks/{task_id}/logs/stream?after_id=...`，`StreamingResponse` + `text/event-stream`，服务端短间隔轮询增量；任务进入 `COMPLETED` / `FAILED` / `CANCELED` 且无新行后发送 `terminal` 事件并结束。
3. **前端**：任务详情 Drawer 内嵌 **日志控制台**（深色背景、`overflow-y: auto`）；每条 `message` 经 **ansi_up** 转成 HTML 片段后 `dangerouslySetInnerHTML`（仅信任来自自有后端的日志内容）。
4. **失败原因**：优先展示 `import_tasks.last_error` + 最近若干条 `level=ERROR` 日志；与 SSE 互补。

### 3.3 与 WebSocket 的取舍

- **SSE**：单向、HTTP/1.1 友好、易穿透代理；适合「只读日志流」。
- **WebSocket**：双向、适合后续「远程取消 / 调速」；可在第二阶段替换或并存。

---

## 4. 补充点 2：类型安全闭环（Pydantic → TypeScript）

### 4.1 方案

1. **单一契约源**：以 FastAPI 导出的 **`openapi.json`** 为准（Import Server 与 BFF 各一份或合并路由到同一 app 长期目标）。
2. **生成**：开发依赖 **`openapi-typescript`**（或 `openapi-typescript-fetch`），脚本在 CI / `pnpm run codegen` 中拉取 `http://127.0.0.1:9002/openapi.json`（及 BFF 的 `http://127.0.0.1:9003/openapi.json`）生成 **`src/gen/import-server.d.ts`** 等。
3. **约束**：禁止手写与 OpenAPI 重复的 DTO；后端字段重命名须同步跑 codegen 并让 TypeScript 编译失败以发现破坏。
4. **收益**：减少前后端字段拼写、可选字段、枚举不一致类 bug（经验上可显著降低低级联调问题）。

---

## 5. 补充点 3：数据预览（Data Preview Modal）

### 5.1 场景

- 资产检索页用户在批量生成代码前，希望 **预览** 单条资产：图片缩略、JSON 片段、CSV 前 N 行等。

### 5.2 方案

1. **接口**：`GET /api/catalog/assets/{id}/preview`（BFF）。
2. **规则（分阶段）**：
   - **`storage_protocol = cephfs` 且 `s3_path` 为 `cephfs://` URI**：解析为挂载内绝对路径，校验落在 `CEPHFS_ROOT` 下；**图片**返回 `image/*` **流**；**文本类**（`.json`/`.csv`/`.txt` 等）在服务端读 **上限字节**（如 256KiB），UTF-8 解码失败则回退 `latin-1` 并标记 `encoding`，返回 JSON `{ kind: "text", preview, truncated }`。
   - **纯 S3**：首阶段可返回 `501` 与说明「需预签名或 Range GET」；后续接 RGW 服务端 Range 读。
3. **安全**：仅允许白名单后缀 + 大小上限 + 路径规范化，防止任意文件读取。

---

## 6. 补充点 4：极端情况下的状态恢复

### 6.1 表单草稿

- **导入配置**（sources 列表、`dataset_name`、协议、并发等）使用 **`localStorage`**（或体积更大时用 **IndexedDB**）以固定 key（如 `midplatform.importDraft.v1`）**防抖写入**（如 300ms）。
- 进入页面时恢复；成功创建任务后可选择清除草稿。

### 6.2 长任务与刷新

- 以 **`task_id`** 为真源：前端用 **TanStack Query** `refetchInterval` 轮询 `GET /import/tasks/{id}`，刷新页面后只要 `task_id` 仍在 URL 或用户从列表重新进入，进度即可续上。
- **SSE** 与轮询独立：SSE 断线可重连并带上最新 `after_id`。

---

## 7. 补充点 5：并发控制与线程池

### 7.1 问题

- FastAPI `async` 路由中若直接执行 **同步阻塞 IO**（`shutil.copytree`、大文件 `read`、 boto3 同步调用），会阻塞事件循环，拖慢所有并发请求。

### 7.2 规范

| 类型 | 做法 |
|------|------|
| 轻量同步查询 | 短事务 + 索引良好的 SQL；必要时仍放线程池 |
| 重 IO / CPU | `asyncio.to_thread` 或 **`run_in_executor(ThreadPoolExecutor)`** |
| 长时导入 / 全库扫描 | 已有 **后台线程**（Import）或引入 **Celery/RQ**；HTTP 仅返回 **job_id** + 状态查询 |

### 7.3 与现网对齐

- **导入拷贝**已在 `ImportManager` 的 worker 线程中执行，不占用 asyncio loop。
- **BFF 预览读盘**必须在 **`to_thread`** 中执行，避免阻塞 SSE/其他 API。

---

## 8. 分阶段落地（与仓库实现对应）

| 阶段 | 内容 | 状态 |
|------|------|------|
| P0 | 本文档 + Import Server **增量日志 + SSE** | 已实现 |
| P0 | **BFF** 最小应用：健康检查、**catalog 预览**、线程池读文件 | 已实现 |
| P0 | **前端** 四主导航：**总览 / 资产检索 / 自动化入库 / 存储池**（与 Streamlit 菜单对齐） | 已实现 |
| P0 | **BFF**：总览统计、数据集聚合、cephfs 容量、目录检索 API、路径段、分页检索、训练代码片段、预览、预签名、CephFS 扫描/对账、RGW 探测与桶扫描 | 已实现 |
| P0 | **`openapi-typescript` 脚本**（拉 Import Server OpenAPI） | 已提供脚本 |
| P1 | BFF 反向代理 Import（浏览器单源）+ 生产 Nginx 同域 | 待办 |
| P2 | 下线 Streamlit 或仅只读跳转 | 待办 |

---

## 9. 本地启动（开发）

1. 启动中台子进程（含 Import Server；可选再启 BFF，见 `start_midplatform.py` 或单独 uvicorn）。
2. **Import Server**：默认 `9002`。
3. **BFF**：默认 `9003`（环境变量 `BFF_PORT`）。
4. **前端**：默认已由 `start_midplatform.py` 在同一终端内拉起 **`npm run dev`**（`MIDPLATFORM_VITE=1`，默认开启）；仅需事先在 `frontend/` 执行过一次 `npm install`。若未安装 Node/npm，脚本会跳过 Vite 并打印说明。显式关闭：`MIDPLATFORM_VITE=0`。
5. **类型生成**：Import Server 已运行时于 `frontend/` 执行 `npm run codegen`（生成 `src/gen/import-server.ts`）。
6. **一键启动运行日志（落盘，默认保留 24h）**：见 `docs/midplatform-run-log.md`；缺陷修复履历见 `docs/midplatform-issue-fixes.md`（与 SOP 第 4.4 / 8.1 节交叉引用，变更时请同步更新）。

---

## 10. 验收清单（摘录）

- [ ] 导入失败时，详情页可见 **`last_error`** + 红色级别日志 + ANSI 着色正常。
- [ ] SSE 在任务结束后自动结束，无僵尸连接。
- [ ] `npm run codegen` 后前端类型与 OpenAPI 一致（建议在 CI 中校验）。
- [ ] cephfs 资产预览：图片与文本类路径行为符合安全与白名单。
- [ ] 刷新页面后，同一 `task_id` 进度与日志可续（先历史 `logs?after_id=0` 再 SSE 可选）。
- [ ] 导入表单刷新后草稿仍在（localStorage）。

---

## 11. 参考路径（代码）

- Import Server：`robot_crawler/database/import_server.py`
- 导入领域逻辑：`robot_crawler/database/import_service.py`
- BFF：`robot_crawler/web/bff_app.py`
- 前端：`frontend/`
- 一键启动：`robot_crawler/database/start_midplatform.py`
- 运行日志说明：`docs/midplatform-run-log.md`
- 问题修复记录：`docs/midplatform-issue-fixes.md`

---

## 12. 与本需求「五项补充」对照

| 补充项 | 文档章节 | 已实现代码位置 |
|--------|----------|----------------|
| 1 实时日志流（AnsiUp + SSE） | §3 | `import_server.py`：`/import/tasks/{id}/logs/stream`；`import_service.py`：`list_logs_incremental`；`frontend/src/components/LogConsole.tsx` |
| 2 Pydantic → TS | §4 | `frontend/package.json` 脚本 `codegen` → `src/gen/import-server.ts` |
| 3 数据预览 | §5 | `web/bff_app.py`：`GET /api/catalog/assets/{id}/preview`（P0 仅 cephfs 挂载内文件） |
| 4 状态恢复 | §6 | `frontend/src/pages/ImportHubPage.tsx`：localStorage 草稿 + 任务列表 `refetchInterval` |
| 5 并发 / 线程池 | §7 | BFF 预览：`starlette.concurrency.run_in_threadpool`；导入拷贝仍在 `ImportManager` 后台线程 |

