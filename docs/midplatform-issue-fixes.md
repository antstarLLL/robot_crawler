# 数据中台问题修复记录

本文档用于沉淀**已确认的根因与修复**，便于排障与交接；与 `数据中台SOP.md`、`docs/midplatform-run-log.md` 配合使用。

## 维护约定（请同步执行）

1. **何时更新**：修复已对用户可见或可复现的缺陷（前端白屏、接口 5xx、一键启动失败等）后，尽量在同一 MR/提交中追加一条记录。
2. **写什么**：现象（可搜索的关键词）、根因一句话、修复要点（配置/代码路径）、可选关联提交或日期。
3. **不写什么**：未验证的猜测、与数据中台无关的通用笔记。

---

## 记录表

| 日期 | 现象 / 报错摘要 | 根因 | 修复要点 | 相关路径或说明 |
| --- | --- | --- | --- | --- |
| 2026-05-13 | React：`Objects are not valid as a React child (found: object with keys {detail})` | FastAPI 错误体常为 `{ "detail": ... }`，被当作 React 子节点或 `Alert.description` 渲染 | 使用 `formatAxiosError()` 将 `detail` 与整段 body 规范为字符串；`message.error` / 错误展示统一走该工具 | `frontend/src/utils/formatAxiosError.ts`，各 Page / `PathBrowser` / `CephfsChunkUpload` 等 |
| 2026-05-13 | React 总览白屏或整页崩溃 | 饼图在数据全零等边界下易触发图表库异常；未捕获的子树错误导致整页不可用 | 饼图仅在汇总值大于 0 时渲染；根组件外包裹 `ErrorBoundary` | `frontend/src/pages/OverviewPage.tsx`，`frontend/src/ErrorBoundary.tsx`，`frontend/src/main.tsx` |
| 2026-05-13 | 一键启动子进程排障不便 | 历史版本仅终端输出，无统一落盘 | 子进程 stdout/stderr 按会话写入 `logs/midplatform_run/`，默认保留 24h | `database/start_midplatform.py`，`database/run_process_log.py`，本文档同目录 `midplatform-run-log.md` |
| 2026-05-13 | 顶栏 **Import（:9002）失败**；或总览等多处接口 **Not Found** | ① 健康检查曾请求 **`/import/healthz`** 而服务端仅有 **`/healthz`** → 404；② **`vite preview`** 未配 proxy；③ **Vite 硬编码 9003**，与 `BFF_PORT` 实际不一致时 `/api` 打到别的进程，返回 **Not Found** | ① Import Server 增加 **`GET /import/healthz`**；② `preview` 与 `server` 共用 proxy；③ `vite.config.ts` 用 **`BFF_PORT` / `IMPORT_SERVER_PORT`** 拼代理；一键启动向 Vite 子进程 **写入上述环境变量** | `import_server.py`，`vite.config.ts`，`start_midplatform.py`，`frontend/.env.example` |
| 2026-05-13 | 运行日志 / 终端：`ModuleNotFoundError: No module named 'boto3'`，Import Server 无法 import | `datalake_manager` 在模块顶层 `import boto3`，未安装依赖时 **import_server 整进程无法加载** | `boto3`/`botocore` 改为可选导入；真正连 RGW 时在 `_make_s3_client` / `connect_rgw_from_env` 内 `ImportError` 提示安装 `database/requirements.txt` | `database/datalake_manager.py`；环境请执行 `pip install -r database/requirements.txt` |
| 2026-05-13 | 环境缺包导致子进程秒退 | 未在 venv 中安装 `database/requirements.txt` | 一键脚本默认 **`MIDPLATFORM_AUTO_PIP=1`**：缺 `uvicorn/fastapi/streamlit/boto3/sqlalchemy/psycopg2` 时用**当前** `sys.executable -m pip install -r database/requirements.txt`；可 `MIDPLATFORM_AUTO_PIP=0` 关闭 | `database/start_midplatform.py` |
| 2026-05-13 | `streamlit` 缺失导致 dashboard `rc=1`；或 BFF/Vite **端口已被占用** | 当前 Python 环境未装全依赖；或其它进程占用 9003/5173 | 依赖见上条自动安装；端口需结束旧进程或改 **`BFF_PORT`**、**`MIDPLATFORM_VITE_PORT`**；脚本会 **启动后短时检测子进程** 并提示查看 `logs/midplatform_run/...` | `database/start_midplatform.py` |
| 2026-05-13 | `GET /api/overview/*` 恒 404，同进程日志里 `/api/health` 仍可能 200 | 9003 上跑的 **不是**当前仓库的 `bff_app`（旧代码 / 错 PYTHONPATH / site-packages 旧包） | BFF 启动日志 **`midplatform-bff: module_file=... routes=3`**；`MIDPLATFORM_BFF_DEBUG=1` 时 **`/api/health`** 返回 `bff_module_file`；**openapi.json** 检索 `overview` | `web/bff_app.py`，`数据中台SOP.md` §9.8 |

---

## 索引

- 启动与健康检查：`数据中台SOP.md` 第 4 章。
- 落盘运行日志：`midplatform-run-log.md`。
