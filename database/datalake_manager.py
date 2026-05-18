"""
数据入湖 SDK：Ceph RGW (S3) 上传 + PostgreSQL 元数据登记。
凭证优先从环境变量读取；若存在 `.env` 且已安装 python-dotenv 则自动加载。
"""
from __future__ import annotations

import json
import os
import random
from pathlib import Path
from typing import Any, Callable, Optional, Tuple

try:
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ClientError
except ImportError:  # 允许仅 CephFS/本机导入场景在未装 boto3 时仍能 import 本模块
    boto3 = None  # type: ignore[assignment,misc]
    Config = None  # type: ignore[assignment,misc]
    ClientError = None  # type: ignore[assignment,misc]

from sqlalchemy import create_engine, text

_PACKAGE_DIR = Path(__file__).resolve().parent

try:
    from dotenv import load_dotenv

    # 从 `database/` 目录加载，避免你从其它 cwd 启动 streamlit/python 时读不到 `.env`
    load_dotenv(_PACKAGE_DIR / ".env")
    # `.env.example` 仅是模板；若你误把密钥只写在示例文件里，此处作兜底（生产请用 `.env` 且勿把真密钥提交进仓库）
    if not (os.getenv("CEPH_ACCESS_KEY") or "").strip():
        load_dotenv(_PACKAGE_DIR / ".env.example")
except ImportError:
    pass


def _env(name: str, default: str = "") -> str:
    v = os.getenv(name, default)
    return v.strip() if isinstance(v, str) else default


def _require_boto3() -> None:
    if boto3 is None or Config is None:
        raise ImportError(
            "未安装 boto3/botocore，无法使用 RGW(S3)。请执行: pip install 'boto3>=1.34.0' "
            "（或 pip install -r database/requirements.txt）。仅使用 CephFS 本地导入时，"
            "安装该依赖后 Import Server 才能完整启动。"
        )
    """多 RGW 节点软负载（随机探测可用端点）+ 上传失败时切换端点重试。"""

    def __init__(
        self,
        pg_password: Optional[str] = None,
        pg_user: Optional[str] = None,
        pg_host: Optional[str] = None,
        pg_port: Optional[str] = None,
        pg_db: Optional[str] = None,
        ceph_access_key: Optional[str] = None,
        ceph_secret_key: Optional[str] = None,
        ceph_endpoints: Optional[list] = None,
        bucket: Optional[str] = None,
        region: Optional[str] = None,
        skip_s3_probe: bool = False,
    ):
        self.pg_user = pg_user or _env("PG_USER", "postgres")
        self.pg_password = pg_password if pg_password is not None else _env("PG_PASSWORD", "123")
        self.pg_host = pg_host or _env("PG_HOST", "127.0.0.1")
        self.pg_port = pg_port or _env("PG_PORT", "5433")
        self.pg_db = pg_db or _env("PG_DB", "datasets")

        self.engine = create_engine(
            f"postgresql://{self.pg_user}:{self.pg_password}"
            f"@{self.pg_host}:{self.pg_port}/{self.pg_db}"
        )

        raw_eps = ceph_endpoints or _env(
            "CEPH_ENDPOINTS",
            "http://192.168.201.21:7480,http://192.168.201.22:7480,http://192.168.201.23:7480",
        )
        self.endpoints = [e.strip() for e in raw_eps.split(",") if e.strip()]
        self.bucket = bucket or _env("CEPH_BUCKET", "robotics-datasets")
        self.region = region or _env("CEPH_REGION", "us-east-1")

        self.access_key = ceph_access_key or _env("CEPH_ACCESS_KEY", "JQ822P5KNP69KB67AG9L")
        self.secret_key = ceph_secret_key or _env(
            "CEPH_SECRET_KEY", "NdBMDHrPeszCuUZeEEDFgaO4MKROVuACB7kVnE9c"
        )

        self.s3_client: Optional[Any] = None
        self._current_endpoint: Optional[str] = None

        self.ensure_schema()

        if not skip_s3_probe:
            if self.access_key and self.secret_key:
                self.s3_client, self._current_endpoint = self._pick_working_s3_client()
            else:
                raise ValueError("CEPH_ACCESS_KEY / CEPH_SECRET_KEY 不能为空")

    @staticmethod
    def _make_s3_client(
        endpoint: str,
        access_key: str,
        secret_key: str,
        region: str,
    ):
        _require_boto3()
        assert Config is not None and boto3 is not None
        cfg = Config(
            retries={"max_attempts": 3, "mode": "standard"},
            signature_version="s3v4",
            s3={"addressing_style": "path"},
        )
        return boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region,
            config=cfg,
        )

    def _pick_working_s3_client(self) -> Tuple[Any, str]:
        if not self.access_key or not self.secret_key:
            raise ValueError("CEPH_ACCESS_KEY / CEPH_SECRET_KEY 为空")

        order = list(self.endpoints)
        random.shuffle(order)
        last_err: Optional[Exception] = None
        for ep in order:
            client = self._make_s3_client(ep, self.access_key, self.secret_key, self.region)
            try:
                client.list_buckets()
                return client, ep
            except Exception as e:
                last_err = e
        raise RuntimeError(f"所有 Ceph RGW 端点均不可用，最后一次错误: {last_err}")

    def refresh_s3_client(self) -> None:
        """鉴权失败或网络抖动时可手动刷新客户端。"""
        self.s3_client, self._current_endpoint = self._pick_working_s3_client()

    def ensure_schema(self) -> None:
        """创建表及 metadata JSONB 的 GIN 索引（与开发文档一致）。"""
        ddl = """
        CREATE TABLE IF NOT EXISTS datasets_catalog (
            id SERIAL PRIMARY KEY,
            dataset_name VARCHAR(100) NOT NULL,
            file_name VARCHAR(255) NOT NULL,
            s3_path VARCHAR(500) UNIQUE NOT NULL,
            file_size_bytes BIGINT,
            download_status VARCHAR(50) DEFAULT 'PENDING',
            metadata JSONB,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            storage_protocol VARCHAR(20) DEFAULT 's3'
        );
        """
        idx = """
        CREATE INDEX IF NOT EXISTS idx_datasets_catalog_metadata_gin
        ON datasets_catalog USING GIN (metadata);
        """
        with self.engine.connect() as conn:
            conn.execute(text(ddl))
            # 旧表平滑升级：若历史环境中缺少新列，则补充之
            conn.execute(
                text(
                    """
                    DO $$
                    BEGIN
                        IF NOT EXISTS (
                            SELECT 1
                            FROM information_schema.columns
                            WHERE table_name = 'datasets_catalog'
                              AND column_name = 'storage_protocol'
                        ) THEN
                            ALTER TABLE datasets_catalog
                            ADD COLUMN storage_protocol VARCHAR(20) DEFAULT 's3';
                        END IF;
                    END$$;
                    """
                )
            )
            conn.execute(text(idx))
            conn.commit()

    def ensure_bucket(self) -> None:
        assert self.s3_client is not None
        names = [b["Name"] for b in self.s3_client.list_buckets().get("Buckets", [])]
        if self.bucket not in names:
            self.s3_client.create_bucket(Bucket=self.bucket)

    def _upload_via_any_endpoint(self, local_path: str, s3_key: str) -> None:
        """上传失败时轮换端点重试。"""
        assert self.access_key and self.secret_key
        order = list(self.endpoints)
        random.shuffle(order)
        last_err: Optional[Exception] = None
        for ep in order:
            client = self._make_s3_client(ep, self.access_key, self.secret_key, self.region)
            try:
                try:
                    client.head_bucket(Bucket=self.bucket)
                except Exception as be:
                    if ClientError is not None and isinstance(be, ClientError):
                        client.create_bucket(Bucket=self.bucket)
                    else:
                        raise
                client.upload_file(local_path, self.bucket, s3_key)
                self.s3_client = client
                self._current_endpoint = ep
                return
            except Exception as e:
                last_err = e
        raise last_err  # type: ignore[misc]

    def upload_and_register(
        self,
        local_path: str,
        dataset_name: str,
        meta_dict: dict,
        remove_local: bool = True,
        protocol: str = "s3",
    ) -> bool:
        """
        入湖事务（双轨制）：根据 protocol 选择 S3 或 CephFS，然后登记到 PG。

        protocol:
            - "s3"     : 通过 RGW 上传到对象存储（默认，兼容现有逻辑）
            - "cephfs" : 复制到挂载目录（如 /mnt/cephfs_data），适合频繁改写/小型数据集
        """
        if not os.path.exists(local_path):
            return False

        file_name = os.path.basename(local_path)
        file_size = os.path.getsize(local_path)
        protocol_norm = (protocol or "s3").strip().lower()

        # 路径字段仍复用 s3_path 列，只是语义扩展为“统一 URI”
        if protocol_norm == "s3":
            s3_key = f"{dataset_name}/{file_name}"
            uri = f"s3://{self.bucket}/{s3_key}"
        elif protocol_norm == "cephfs":
            cephfs_root = _env("CEPHFS_ROOT", "/mnt/cephfs_data")
            target_dir = os.path.join(cephfs_root, dataset_name)
            os.makedirs(target_dir, exist_ok=True)
            target_path = os.path.join(target_dir, file_name)

            import shutil

            shutil.copy2(local_path, target_path)
            uri = f"cephfs://{target_path}"
            # CephFS 路径已就绪，无需再走对象存储上传
            s3_key = None  # 仅为类型提示占位
        else:
            raise ValueError(f"未知的存储协议: {protocol!r}，仅支持 's3' 或 'cephfs'")

        meta_json = json.dumps(meta_dict, ensure_ascii=False)

        try:
            if protocol_norm == "s3":
                # S3/RGW 入湖：上传对象
                assert s3_key is not None
                self._upload_via_any_endpoint(local_path, s3_key)

            with self.engine.connect() as conn:
                sql = text(
                    """
                    INSERT INTO datasets_catalog
                    (dataset_name, file_name, s3_path, file_size_bytes, download_status, metadata, storage_protocol)
                    VALUES (:d_name, :f_name, :s_path, :size, 'COMPLETED', CAST(:meta AS JSONB), :protocol)
                    ON CONFLICT (s3_path) DO NOTHING;
                    """
                )
                conn.execute(
                    sql,
                    {
                        "d_name": dataset_name,
                        "f_name": file_name,
                        "s_path": uri,
                        "size": file_size,
                        "meta": meta_json,
                        "protocol": protocol_norm,
                    },
                )
                conn.commit()

            if remove_local:
                os.remove(local_path)
            return True

        except Exception as e:
            print(f"Data Lake Ingestion Error: {e}")
            return False

    def upload_and_register_with_key(
        self,
        local_path: str,
        *,
        dataset_name: str,
        object_key: str,
        meta_dict: dict,
        remove_local: bool = True,
        protocol: str = "s3",
        file_name_override: Optional[str] = None,
    ) -> bool:
        """
        与 upload_and_register 类似，但允许调用方指定对象 key（用于目录递归上传，保留相对路径）。
        - protocol="s3" 时：uri = s3://bucket/<object_key>
        - protocol="cephfs" 时：仍按 basename 写入；object_key 仅用于 metadata/URI 组织
        """
        if not os.path.exists(local_path):
            return False

    def register_only(
        self,
        *,
        dataset_name: str,
        file_name: str,
        uri: str,
        file_size_bytes: int,
        meta_dict: dict,
        protocol: str = "cephfs",
    ) -> bool:
        """
        仅登记元数据到 PostgreSQL（不上传/不复制）。适用于：
        - 文件已直接写入 CephFS 挂载目录
        - 外部系统已完成上传，只需要同步落库
        """
        meta_json = json.dumps(meta_dict or {}, ensure_ascii=False)
        protocol_norm = (protocol or "cephfs").strip().lower()
        try:
            with self.engine.connect() as conn:
                sql = text(
                    """
                    INSERT INTO datasets_catalog
                    (dataset_name, file_name, s3_path, file_size_bytes, download_status, metadata, storage_protocol)
                    VALUES (:d_name, :f_name, :s_path, :size, 'COMPLETED', CAST(:meta AS JSONB), :protocol)
                    ON CONFLICT (s3_path) DO NOTHING;
                    """
                )
                conn.execute(
                    sql,
                    {
                        "d_name": dataset_name,
                        "f_name": file_name,
                        "s_path": uri,
                        "size": int(file_size_bytes or 0),
                        "meta": meta_json,
                        "protocol": protocol_norm,
                    },
                )
                conn.commit()
            return True
        except Exception as e:
            print(f"Data Lake Register Error: {e}")
            return False
        file_name = file_name_override or os.path.basename(local_path)
        file_size = os.path.getsize(local_path)
        protocol_norm = (protocol or "s3").strip().lower()

        if protocol_norm == "s3":
            key = (object_key or "").lstrip("/")
            if not key:
                key = f"{dataset_name}/{file_name}"
            uri = f"s3://{self.bucket}/{key}"
        elif protocol_norm == "cephfs":
            # 复用原 cephfs 逻辑：放到 CEPHFS_ROOT/<dataset_name>/<file_name>
            cephfs_root = _env("CEPHFS_ROOT", "/mnt/cephfs_data")
            target_dir = os.path.join(cephfs_root, dataset_name)
            os.makedirs(target_dir, exist_ok=True)
            target_path = os.path.join(target_dir, file_name)
            import shutil

            shutil.copy2(local_path, target_path)
            uri = f"cephfs://{target_path}"
            key = None
        else:
            raise ValueError(f"未知的存储协议: {protocol!r}，仅支持 's3' 或 'cephfs'")

        meta_json = json.dumps(meta_dict, ensure_ascii=False)
        try:
            if protocol_norm == "s3":
                assert key is not None
                self._upload_via_any_endpoint(local_path, key)
            with self.engine.connect() as conn:
                sql = text(
                    """
                    INSERT INTO datasets_catalog
                    (dataset_name, file_name, s3_path, file_size_bytes, download_status, metadata, storage_protocol)
                    VALUES (:d_name, :f_name, :s_path, :size, 'COMPLETED', CAST(:meta AS JSONB), :protocol)
                    ON CONFLICT (s3_path) DO NOTHING;
                    """
                )
                conn.execute(
                    sql,
                    {
                        "d_name": dataset_name,
                        "f_name": file_name,
                        "s_path": uri,
                        "size": file_size,
                        "meta": meta_json,
                        "protocol": protocol_norm,
                    },
                )
                conn.commit()
            if remove_local and os.path.isfile(local_path):
                os.remove(local_path)
            return True
        except Exception as e:
            print(f"Data Lake Ingestion Error: {e}")
            return False

    @property
    def active_endpoint(self) -> Optional[str]:
        return self._current_endpoint


# ---- 看板 / 运维：仅从环境变量连接 RGW（不访问 PostgreSQL）----


def _ceph_endpoints_from_env() -> list:
    raw = _env(
        "CEPH_ENDPOINTS",
        "http://192.168.201.21:7480,http://192.168.201.22:7480,http://192.168.201.23:7480",
    )
    return [e.strip() for e in raw.split(",") if e.strip()]


def connect_rgw_from_env(
    access_key: Optional[str] = None,
    secret_key: Optional[str] = None,
    region: Optional[str] = None,
    endpoints: Optional[list] = None,
) -> Tuple[Any, str]:
    """
    建立可用的 S3 兼容客户端（与 DataLakeManager 相同的探测逻辑）。
    不初始化数据库，供 Streamlit 等仅查看 Ceph 状态时使用。
    """
    _require_boto3()
    ak = (access_key if access_key is not None else _env("CEPH_ACCESS_KEY", ""))
    sk = (secret_key if secret_key is not None else _env("CEPH_SECRET_KEY", ""))
    if not ak or not sk:
        raise ValueError("CEPH_ACCESS_KEY / CEPH_SECRET_KEY 未配置")

    reg = region if region is not None else _env("CEPH_REGION", "us-east-1")
    eps = endpoints if endpoints is not None else _ceph_endpoints_from_env()
    if not eps:
        raise ValueError("CEPH_ENDPOINTS 为空")

    order = list(eps)
    random.shuffle(order)
    last_err: Optional[Exception] = None
    for ep in order:
        client = DataLakeManager._make_s3_client(ep, ak, sk, reg)
        try:
            client.list_buckets()
            return client, ep
        except Exception as e:
            last_err = e
    raise RuntimeError(f"无法连接任何 RGW 端点，最后一次错误: {last_err}")


def head_bucket_status(client: Any, bucket: str) -> Tuple[bool, Optional[str]]:
    try:
        client.head_bucket(Bucket=bucket)
        return True, None
    except Exception as e:
        if ClientError is not None and isinstance(e, ClientError):
            return False, e.response.get("Error", {}).get("Message") or str(e)
        return False, str(e)


def parse_s3_uri(s3_uri: str) -> Tuple[str, str]:
    """解析 `s3://bucket/key`（key 可包含 `/` 多级路径）。"""
    u = (s3_uri or "").strip()
    if not u.lower().startswith("s3://"):
        raise ValueError(f"期望 s3://bucket/object_key，收到: {s3_uri!r}")
    rest = u[5:].lstrip("/")
    if "/" not in rest:
        raise ValueError(f"缺少 object key：{s3_uri!r}")
    bucket, key = rest.split("/", 1)
    bucket, key = bucket.strip(), key.strip()
    if not bucket or not key:
        raise ValueError(f"无效的 s3 路径：{s3_uri!r}")
    return bucket, key


def presigned_get_object_url(
    client: Any,
    bucket: str,
    key: str,
    expires_in: int = 3600,
) -> str:
    """
    生成 GetObject 预签名 URL：客户端直链从 RGW 拉取，不经 Streamlit 中转。
    expires_in：秒数；各厂商上限不同，常见不超过 7 天。
    """
    exp = int(expires_in)
    if exp < 60:
        raise ValueError("expires_in 过短（建议 >= 60 秒）")
    return client.generate_presigned_url(
        ClientMethod="get_object",
        Params={"Bucket": bucket, "Key": key},
        ExpiresIn=exp,
    )


def scan_bucket_usage(
    client: Any,
    bucket: str,
    prefix: str = "",
    max_objects: Optional[int] = None,
    page_size: int = 1000,
    progress_cb: Optional[Callable[[int], None]] = None,
) -> dict:
    """
    通过 ListObjectsV2 分页汇总对象数量与字节数（S3/RGW 无“桶总量”单接口时的标准做法）。

    max_objects:
        - None：列举完整桶（对象极多时会非常慢，慎用）
        - 正整数：最多统计前 N 个对象，truncated=True 表示未扫完
    """
    total_bytes = 0
    total_count = 0
    token: Optional[str] = None

    while True:
        kwargs: dict = {"Bucket": bucket, "MaxKeys": min(1000, max(1, page_size))}
        if prefix:
            kwargs["Prefix"] = prefix
        if token:
            kwargs["ContinuationToken"] = token

        resp = client.list_objects_v2(**kwargs)
        contents = resp.get("Contents") or []

        for obj in contents:
            total_bytes += int(obj.get("Size") or 0)
            total_count += 1
            if progress_cb:
                progress_cb(total_count)
            if max_objects is not None and total_count >= max_objects:
                return {
                    "bucket": bucket,
                    "prefix": prefix or "(整桶)",
                    "object_count": total_count,
                    "total_bytes": total_bytes,
                    "truncated": True,
                    "completed_full_scan": False,
                }

        if resp.get("IsTruncated"):
            token = resp.get("NextContinuationToken")
            if not token:
                break
        else:
            break

    return {
        "bucket": bucket,
        "prefix": prefix or "(整桶)",
        "object_count": total_count,
        "total_bytes": total_bytes,
        "truncated": False,
        "completed_full_scan": True,
    }
