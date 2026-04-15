# robot_crawler 数据中台 SOP

## 1. 适用范围

本文档适用于仓库 [robot_crawler](/home/ubuntu/IDE/robot_crawler) 当前实现的数据中台，覆盖以下内容：

- 数据中台环境准备
- 一键启动与健康检查
- 登录、检索、分发、扫描落库、导入入库的标准操作
- 关键接口、关键数据表、任务状态与常见故障处理

本文档基于当前代码实现整理，核心目录为：

- [database/](/home/ubuntu/IDE/robot_crawler/database)
- [db/](/home/ubuntu/IDE/robot_crawler/db)
- [database/start_midplatform.py](/home/ubuntu/IDE/robot_crawler/database/start_midplatform.py)

## 2. 系统组成

数据中台不是单一页面，而是 4 个服务加 1 个 PostgreSQL 元数据库的组合。

| 组件 | 入口文件 | 默认端口 | 作用 |
| --- | --- | ---: | --- |
| Dashboard | [database/dashboard.py](/home/ubuntu/IDE/robot_crawler/database/dashboard.py) | `8501` | Streamlit 可视化中台，提供登录、检索、导入、分发、存储状态页面 |
| Import Server | [database/import_server.py](/home/ubuntu/IDE/robot_crawler/database/import_server.py) | `9002` | 导入任务创建、任务管理、路径校验、路径浏览、CephFS 浏览器分块上传 |
| Auth Server | [database/auth_server.py](/home/ubuntu/IDE/robot_crawler/database/auth_server.py) | `9003` | 注册、登录、登出、刷新 token、登录态查询 |
| CephFS Download Server | [database/cephfs_download_server.py](/home/ubuntu/IDE/robot_crawler/database/cephfs_download_server.py) | `9000` | 为 `cephfs://` 资产生成可下载 HTTP 链接 |
| PostgreSQL | 外部服务 | `5433` | 保存资产目录、导入任务、登录账号、下载任务等元数据 |

### 2.1 数据流

1. 用户访问 Dashboard。
2. Dashboard 通过 `AUTH_BASE_URL` 调用 Auth Server 完成登录。
3. Dashboard 通过 `IMPORT_SERVER_BASE_URL` 调用 Import Server 创建导入任务或上传文件。
4. Import Server / Import Service 将文件写入 Ceph RGW 或 CephFS，并登记到 PostgreSQL。
5. 用户在“数据资产检索”页查看 `datasets_catalog` 中的资产，并生成下载链接。
6. CephFS 资产通过 Download Server 下载，S3 资产通过 RGW 预签名 URL 下载。

## 3. 环境准备

### 3.1 Python 依赖

建议在项目根目录创建虚拟环境：

```bash
cd /home/ubuntu/IDE/robot_crawler
python3 -m venv .venv
source .venv/bin/activate
pip install -U pip
pip install -r requirements.txt -r database/requirements.txt fastapi uvicorn
```

说明：

- 仓库已有 [requirements.txt](/home/ubuntu/IDE/robot_crawler/requirements.txt) 和 [database/requirements.txt](/home/ubuntu/IDE/robot_crawler/database/requirements.txt)。
- 当前仓库的依赖文件未显式包含 `fastapi` 与 `uvicorn`，新环境部署时请额外安装。

### 3.2 PostgreSQL 准备

项目默认读取以下 PG 配置：

- `PG_USER=postgres`
- `PG_PASSWORD=123`
- `PG_HOST=127.0.0.1`
- `PG_PORT=5433`
- `PG_DB=datasets`

推荐使用 Docker 启动：

```bash
docker run -d \
  --name robot-db \
  -e POSTGRES_USER=postgres \
  -e POSTGRES_PASSWORD=123 \
  -e POSTGRES_DB=datasets \
  -p 5433:5432 \
  -v robot_pg_data:/var/lib/postgresql/data \
  --restart unless-stopped \
  postgres:16-alpine
```

### 3.3 Ceph / 存储准备

#### RGW / S3 模式

需要配置：

- `CEPH_ENDPOINTS`
- `CEPH_ACCESS_KEY`
- `CEPH_SECRET_KEY`
- `CEPH_BUCKET`
- `CEPH_REGION`

#### CephFS 模式

需要准备本地挂载目录，并确保中台进程有读写权限。

标准推荐目录：

```bash
mkdir -p /home/ubuntu/cephfs/Robotdata
```

注意：

- 当前代码中，`cephfs` 导入根目录实际固定为 `/home/ubuntu/cephfs/Robotdata`。
- 即使请求里传了其他 `cephfs_root`，Import Server 在 `cephfs` 模式下也会强制改写到固定目录。
- 因此生产部署时，建议直接把 CephFS 挂载到 `/home/ubuntu/cephfs/Robotdata`，避免路径不一致。

### 3.4 关键环境变量

| 环境变量 | 默认值 | 用途 |
| --- | --- | --- |
| `MIDPLATFORM_HOST` | `0.0.0.0` | 一键启动时各服务监听地址 |
| `MIDPLATFORM_PUBLIC_HOST` | 自动探测 | 页面上展示给用户访问的主机地址 |
| `DASHBOARD_PORT` | `8501` | Streamlit 端口 |
| `CEPHFS_DL_PORT` | `9000` | CephFS 下载服务端口 |
| `IMPORT_SERVER_PORT` | `9002` | 导入服务端口 |
| `AUTH_SERVER_PORT` | `9003` | 鉴权服务端口 |
| `PG_DSN` | 空 | 若设置则优先覆盖全部 PG_* 配置 |
| `PG_USER/PG_PASSWORD/PG_HOST/PG_PORT/PG_DB` | 见上 | PostgreSQL 连接配置 |
| `CEPH_ENDPOINTS` | 代码内置默认值 | RGW 节点列表，逗号分隔 |
| `CEPH_ACCESS_KEY/CEPH_SECRET_KEY` | 代码内置默认值 | RGW 访问凭证 |
| `CEPH_BUCKET` | `robotics-datasets` | 默认对象桶 |
| `CEPH_REGION` | `us-east-1` | RGW region |
| `CEPHFS_ROOT` | 启动脚本默认设为 `/home/ubuntu/cephfs/Robotdata` | CephFS 扫描、下载与导入根路径 |
| `IMPORT_ALLOWED_ROOTS` | `/home/ubuntu` | “服务器路径导入”可见路径白名单 |
| `AUTH_SECRET` | `auth-secret` | JWT 与 CSRF 签名密钥 |
| `AUTH_COOKIE_SECURE` | `0` | 是否使用 secure cookie |
| `AUTH_COOKIE_DOMAIN` | 空 | cookie 域 |
| `STREAMLIT_SERVER_MAX_UPLOAD_SIZE` | `51200` | Streamlit 上传大小限制，单位 MB |
| `PRESIGN_EXPIRES_SECONDS` | `3600` | S3 直链默认过期时间 |
| `PRESIGN_BULK_MAX` | `50` | 批量生成直链上限 |

## 4. 启动 SOP

### 4.1 推荐启动方式

在项目根目录执行：

```bash
cd /home/ubuntu/IDE/robot_crawler
source .venv/bin/activate
python database/start_midplatform.py
```

该脚本会自动：

- 清理 `8501/9000/9002/9003` 端口占用
- 启动 Download Server、Import Server、Auth Server、Dashboard
- 自动补齐：
  - `CEPHFS_DOWNLOAD_BASE_URL`
  - `IMPORT_SERVER_BASE_URL`
  - `AUTH_BASE_URL`

### 4.2 启动后的访问地址

默认访问入口：

- Dashboard: `http://<服务器IP>:8501`
- Download Server: `http://<服务器IP>:9000`
- Import Server: `http://<服务器IP>:9002`
- Auth Server: `http://<服务器IP>:9003`

### 4.3 健康检查

```bash
curl http://127.0.0.1:9000/healthz
curl http://127.0.0.1:9002/healthz
curl http://127.0.0.1:9003/healthz
```

预期结果：

- `9000` 返回 `{"ok": true, "cephfs_root": "..."}`
- `9002` 返回 `{"ok": true, "pg_dsn": "..."}`
- `9003` 返回 `{"ok": true}`

## 5. 标准操作流程

### 5.1 登录与账号

标准流程：

1. 打开 Dashboard。
2. 首次使用点击“没有账号？注册”。
3. 注册后回到登录页登录。

说明：

- 当前注册逻辑会直接创建 `is_active=1`、`is_verified=1` 的用户。
- 邮件验证、邮件找回密码接口当前是关闭状态。
- 登录失败次数过多会触发锁定，默认规则是 15 分钟内失败 5 次锁定。
- 页面左侧的“用户标识 `visitor_id`”仅用于收藏夹/历史记录隔离，不等同于鉴权身份。

### 5.2 总览仪表盘

页面：`📍 总览仪表盘`

用途：

- 查看资产文件数
- 查看数据集数量
- 查看总容量
- 查看按 `dataset_name` 聚合后的数据集级概览

数据来源：

- PostgreSQL 表 `datasets_catalog`

### 5.3 数据资产检索与分发

页面：`🔍 数据资产检索`

标准操作：

1. 选择数据集、存储协议、状态。
2. 使用搜索框或路径层级筛选缩小范围。
3. 选中目标文件。
4. 进入“下载 / 分发”区域生成下载链接。

下载行为：

- `storage_protocol = s3`：生成 RGW 预签名直链。
- `storage_protocol = cephfs`：拼接 `CEPHFS_DOWNLOAD_BASE_URL/download?uri=cephfs://...`。

注意：

- 批量分发时，如果选中的记录混合了 `s3` 和 `cephfs`，页面会分别按协议生成链接。
- 当前导入任务写入 `datasets_catalog` 时，`file_name` 实际保存的是文件名 basename。
- 如果是目录导入，完整相对路径保存在 `metadata.rel_path` 与 `s3_path` 中，不要只看 `file_name` 判断目录层级。

### 5.4 从 CephFS 扫描落库

页面：`📥 自动化入库` -> `从 CephFS 扫描落库`

适用场景：

- 文件已经在 CephFS 上，只需要登记到 PostgreSQL
- 不需要重新上传或拷贝文件

标准步骤：

1. 输入 `CephFS 挂载根目录`。
2. 可选填写子目录前缀 `prefix`。
3. 可选填写固定 `dataset_name`。
4. 点击“开始扫描并落库”。

落库逻辑：

- 调用 [database/cephfs_scanner.py](/home/ubuntu/IDE/robot_crawler/database/cephfs_scanner.py)
- 遍历文件并写入 `datasets_catalog`
- `storage_protocol = cephfs`
- `metadata.source = cephfs_scan`

默认命名规则：

- 若未指定 `dataset_name`，取扫描根目录下第一层目录名作为 `dataset_name`

### 5.5 客户端本地导入

页面：`📥 自动化入库` -> `本地导入到 Ceph RGW` -> `客户端本地导入（上传）`

该页面实际有两种导入方式。

#### 方式 A：CephFS 断点续传上传

这是页面中明确标注“推荐”的方式。

标准步骤：

1. 选择本地文件。
2. 输入 `dataset_name`。
3. 选择“根目录 / 已有文件夹 / 新建文件夹”。
4. 点击“开始上传/续传”。

特点：

- 通过 Import Server 的 `/upload/cephfs/*` 接口分块上传
- 直接写入 `/home/ubuntu/cephfs/Robotdata`
- 支持暂停、续传、放弃
- 完成后自动登记到 `datasets_catalog`
- 自动写入：
  - `storage_protocol = cephfs`
  - `metadata.source = browser_resumable_upload`

#### 方式 B：普通本地文件/压缩包导入

标准步骤：

1. 上传文件、目录压缩包、`zip/tar/tar.gz/tgz`。
2. 页面会先把上传内容落到 `/tmp/robot_crawler_client_uploads/...`。
3. 点击“保存到存储”创建导入任务。

特点：

- 压缩包会先解压成临时目录，再由 Import Server 作为服务器本地路径导入
- 可选择 `auto / s3 / cephfs`

### 5.6 服务器路径导入

页面：`📥 自动化入库` -> `本地导入到 Ceph RGW` -> `服务器路径导入（高级）`

适用场景：

- 数据已经在服务器本地磁盘
- 需要批量导入一个目录或多个文件

标准步骤：

1. 在白名单根目录中浏览文件。
2. 点击“添加”把文件或目录加入待导入列表。
3. 选择存储协议：
   - `auto`
   - `s3`
   - `cephfs`
4. 可选点击“测试连接”。
5. 设置 `dataset_name`、并发数、重试次数、限速、是否失败回滚。
6. 点击“保存到存储”。

协议说明：

- `auto`：若检测到 `CEPH_ACCESS_KEY` 和 `CEPH_SECRET_KEY`，优先走 `s3`；否则若配置了 `cephfs_root` 则走 `cephfs`。
- `s3`：走 RGW multipart upload。
- `cephfs`：走本地文件复制，使用 `*.partial` 临时文件续传，完成后 rename。

路径限制：

- 可浏览的目录由 `IMPORT_ALLOWED_ROOTS` 控制，默认只有 `/home/ubuntu`

CephFS 模式注意：

- 无论前端填写什么 `cephfs_root`，当前实际写入根目录都是 `/home/ubuntu/cephfs/Robotdata`

### 5.7 导入任务查看、取消与重试

页面：`📥 自动化入库` 页面底部

支持操作：

- 查看任务列表
- 查看单个任务详情
- 查看日志
- 取消任务
- 继续/重试任务

任务状态说明：

| 状态 | 含义 |
| --- | --- |
| `PENDING` | 任务已创建，尚未执行 |
| `RUNNING` | 正在执行 |
| `COMPLETED` | 全部文件已完成 |
| `FAILED` | 任务失败 |
| `CANCELED` | 用户取消 |

实现细节：

- 任务主表为 `import_tasks`
- 文件粒度状态表为 `import_task_items`
- 日志表为 `import_task_logs`
- 若开启“失败回滚”，已写入的 S3 对象或 CephFS 文件以及 catalog 记录会被删除

### 5.8 存储池状态

页面：`⚙️ 存储池状态`

用途：

- 查看当前 RGW 端点
- 检查 bucket 连通性
- 扫描 bucket 对象占用

注意：

- 该页面依赖 `CEPH_*` 环境变量
- 对象很多时，全量扫描会较慢

## 6. API 速查

### 6.1 Auth Server

常用接口：

- `GET /healthz`
- `GET /auth/csrf`
- `POST /auth/register`
- `POST /auth/login`
- `POST /auth/refresh`
- `POST /auth/logout`
- `GET /auth/me`

说明：

- `GET /auth/verify`
- `POST /auth/forgot`
- `POST /auth/reset`

以上 3 个接口当前返回禁用状态，不纳入日常 SOP。

### 6.2 Import Server

常用接口：

- `GET /healthz`
- `POST /import/tasks`
- `GET /import/tasks`
- `GET /import/tasks/{task_id}`
- `GET /import/tasks/{task_id}/logs`
- `POST /import/tasks/{task_id}/cancel`
- `POST /import/tasks/{task_id}/resume`
- `GET /import/protocols`
- `POST /import/protocols/test`
- `POST /import/paths/validate`
- `GET /import/paths/list`

浏览器断点上传接口：

- `POST /upload/cephfs/init`
- `GET /upload/cephfs/{upload_id}/status`
- `PUT /upload/cephfs/{upload_id}/chunk`
- `POST /upload/cephfs/{upload_id}/complete`
- `POST /upload/cephfs/{upload_id}/abort`

### 6.3 Download Server

常用接口：

- `GET /healthz`
- `GET /download?uri=cephfs://...`

### 6.4 创建导入任务示例

```bash
curl -X POST http://127.0.0.1:9002/import/tasks \
  -H 'Content-Type: application/json' \
  -d '{
    "dataset_name": "local_import",
    "sources": ["/home/ubuntu/data/demo_dir"],
    "storage_protocol": "s3",
    "bucket": "robotics-datasets",
    "target_prefix": "local_import",
    "concurrency": 2,
    "bytes_per_sec_limit": 0,
    "retry_limit": 5,
    "rollback_on_failure": false
  }'
```

## 7. 关键数据表

| 表名 | 作用 | 关注字段 |
| --- | --- | --- |
| `datasets_catalog` | 文件级资产目录 | `dataset_name`, `file_name`, `s3_path`, `storage_protocol`, `metadata` |
| `datasets_registry` | 数据集级概览 | `dataset_name`, `file_count`, `total_size_bytes` |
| `import_tasks` | 导入任务主表 | `task_id`, `status`, `dataset_name`, `storage_protocol`, `completed_items`, `last_error` |
| `import_task_items` | 导入文件明细 | `task_id`, `local_path`, `rel_path`, `uploaded_bytes`, `sha256`, `s3_uri`, `last_error` |
| `import_task_logs` | 导入任务日志 | `task_id`, `level`, `message`, `created_at` |
| `import_path_entries` | 页面收藏与历史 | `user_id`, `kind`, `path` |
| `users` | 登录账号 | `username`, `email`, `is_active`, `is_verified` |
| `refresh_tokens` | 刷新 token | `user_id`, `jti`, `expires_at`, `revoked` |
| `login_logs` | 登录审计 | `user_id`, `ip`, `ua`, `success` |
| `download_tasks` | 下载/入湖任务队列 | `task_id`, `source_type`, `status`, `target_url`, `meta` |

建议重点关注：

- 资产是否成功入库：看 `datasets_catalog`
- 导入任务是否卡住：看 `import_tasks` 和 `import_task_logs`
- 单文件失败原因：看 `import_task_items.last_error`

## 8. 运维巡检建议

每天至少执行一次：

```bash
curl http://127.0.0.1:9000/healthz
curl http://127.0.0.1:9002/healthz
curl http://127.0.0.1:9003/healthz
```

建议 SQL：

```sql
SELECT status, COUNT(*) FROM import_tasks GROUP BY status ORDER BY status;
```

```sql
SELECT task_id, status, dataset_name, storage_protocol, completed_items, total_items, last_error
FROM import_tasks
ORDER BY updated_at DESC
LIMIT 20;
```

```sql
SELECT dataset_name, COUNT(*) AS file_count, COALESCE(SUM(file_size_bytes), 0) AS total_bytes
FROM datasets_catalog
GROUP BY dataset_name
ORDER BY total_bytes DESC;
```

## 9. 常见故障与处理

### 9.1 页面提示“未配置导入服务”

原因：

- 没有通过 `start_midplatform.py` 启动
- 或者未设置 `IMPORT_SERVER_BASE_URL`

处理：

- 优先使用一键启动脚本
- 或手动设置 `IMPORT_SERVER_BASE_URL=http://<host>:9002`

### 9.2 `cephfs` 下载失败，提示路径越界或文件不存在

原因：

- `datasets_catalog.s3_path` 中的 `cephfs://` 路径不在 `CEPHFS_ROOT` 下
- Download Server 与实际挂载路径不一致

处理：

- 确认 `CEPHFS_ROOT`
- 确认 catalog 里登记的 URI 与本机真实路径一致
- 推荐统一使用 `/home/ubuntu/cephfs/Robotdata`

### 9.3 服务器路径导入看不到目录

原因：

- 路径不在 `IMPORT_ALLOWED_ROOTS` 白名单中
- 目录权限不足

处理：

- 扩大 `IMPORT_ALLOWED_ROOTS`
- 检查中台进程用户对该目录是否有读权限

### 9.4 `cephfs` 导入报根目录不可写

原因：

- `/home/ubuntu/cephfs/Robotdata` 不存在
- 挂载目录不可写

处理：

```bash
mkdir -p /home/ubuntu/cephfs/Robotdata
chmod u+w /home/ubuntu/cephfs/Robotdata
```

如为挂载点问题，请先修复挂载。

### 9.5 S3 / RGW 连接失败

原因：

- `CEPH_ENDPOINTS`、`CEPH_ACCESS_KEY`、`CEPH_SECRET_KEY` 错误
- bucket 不存在或网络不通

处理：

- 在“服务器路径导入”页点击“测试连接”
- 在“存储池状态”页检查 bucket
- 必要时直接 `curl` RGW 节点或用 `aws s3api --endpoint-url` 验证

### 9.6 登录失败或被锁定

原因：

- 用户名/密码错误
- 连续失败触发锁定

处理：

- 等待锁定窗口结束，默认 15 分钟
- 或直接在 PostgreSQL 的 `users` 表中清理 `failed_login_count` 与 `locked_until`

### 9.7 依赖缺失导致服务起不来

典型报错：

- `ModuleNotFoundError: fastapi`
- `ModuleNotFoundError: uvicorn`
- `ModuleNotFoundError: dotenv`

处理：

```bash
pip install -r requirements.txt -r database/requirements.txt fastapi uvicorn
```

## 10. 推荐使用方式

若以“稳定运维、少踩坑”为目标，推荐按下面顺序使用：

1. 先用 `python database/start_midplatform.py` 一键启动。
2. 首选 `CephFS 断点续传上传` 做浏览器本地上传。
3. 已经在 CephFS 上的历史数据，优先用“从 CephFS 扫描落库”。
4. 批量服务器目录导入时，先点“测试连接”，再创建任务。
5. 导入后统一在“数据资产检索”页做抽检与分发。
