# 数据中台一键启动：运行日志说明

本文档与 `python database/start_midplatform.py` 行为同步维护；若脚本增加子进程或环境变量，请一并更新本节。

## 1. 日志写在哪里

默认根目录：

`<robot_crawler 项目根>/logs/midplatform_run/`

即与 `database/start_midplatform.py` 所在仓库根目录同级下的 `logs/midplatform_run/`。

每次执行一键启动会新建**一个会话子目录**（名称大致为 `YYYYMMDD_HHMMSS`），其内为各子进程的文本日志，例如：

- `cephfs-download.log` — CephFS 下载服务（uvicorn）
- `import-server.log` — Import Server
- `bff.log` — 数据中台 BFF
- `streamlit.log` — Streamlit 看板
- `vite.log` — 前端 Vite（仅当实际启动时存在）

终端仍会显示与各服务一致的输出（脚本内对 stdout 做了镜像）。

## 2. 保留多久（默认 1 天）

每次**启动前**，脚本会根据会话目录的**修改时间**删除整个会话目录：早于「当前时间 − 保留时长」的目录会被删掉。

| 环境变量 | 默认值 | 含义 |
| --- | --- | --- |
| `MIDPLATFORM_RUN_LOG_RETENTION_HOURS` | `24` | 运行日志保留小时数；设为 `0` 表示启动时**不做**按时间清理（仍会持续写新会话目录） |

## 3. 开关与自定义目录

| 环境变量 | 默认值 | 含义 |
| --- | --- | --- |
| `MIDPLATFORM_RUN_LOG` | `1`（启用） | 设为 `0` / `false` / `no` / `off` 时**不落盘**，行为与旧版一致（仅终端输出） |
| `MIDPLATFORM_RUN_LOG_DIR` | `<项目根>/logs/midplatform_run` | 运行日志根目录（其下为各次启动的会话子目录） |
| `MIDPLATFORM_AUTO_PIP` | `1`（开启） | 缺依赖时是否用当前 `python -m pip install -r database/requirements.txt` 自动安装；`0`/`false`/`no`/`off` 则只报错 |

## 4. 常用排查命令

```bash
# 查看最新一次会话目录
ls -lt /home/ubuntu/IDE/robot_crawler/logs/midplatform_run | head

# 跟踪 BFF 输出（路径按你机器上最新会话替换）
tail -f /home/ubuntu/IDE/robot_crawler/logs/midplatform_run/20260513_120000/bff.log
```

## 5. 与 Git

`logs/` 目录默认被仓库根 `.gitignore` 忽略，避免将运行日志提交到版本库。

## 6. 子进程「启动后立刻退出」

若一键启动在控制台打印 **`[fatal] 子进程「…」启动后很快退出`**：

1. 打开本次会话目录下的对应 `*.log`（例如 `import-server.log` 内的 `ModuleNotFoundError`、`Address already in use`）。
2. 依赖问题：默认会由一键脚本用**当前** Python 自动 `pip install -r database/requirements.txt`（`MIDPLATFORM_AUTO_PIP=1`）；若已关闭自动安装或安装失败，请在项目 venv 中手动执行该命令。
3. 端口占用：结束占用端口的旧进程，或设置 **`BFF_PORT`**、**`MIDPLATFORM_VITE_PORT`** 等与现有服务不冲突的值。

## 索引

- 问题修复记录：`midplatform-issue-fixes.md`。