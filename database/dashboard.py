"""
Streamlit 轻量看板：Ceph RGW 占用（可选扫描）+ PostgreSQL 元数据。
启动: streamlit run dashboard.py
"""
from __future__ import annotations

import html
import io
import json
import shutil
import os
import sys
import time
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
import tarfile
import zipfile

import pandas as pd
import requests
import streamlit.components.v1 as components
import streamlit as st
from sqlalchemy import create_engine, text

# Make `robot_crawler` importable when running `streamlit run`.
# We need the parent directory of the `robot_crawler/` package on sys.path.
_HERE = Path(__file__).resolve().parent          # .../robot_crawler/database
_PKG_DIR = _HERE.parent                          # .../robot_crawler
_WS_ROOT = _PKG_DIR.parent                       # .../IDE
if str(_WS_ROOT) not in sys.path:
    sys.path.insert(0, str(_WS_ROOT))

from datalake_manager import (
    connect_rgw_from_env,
    head_bucket_status,
    parse_s3_uri,
    presigned_get_object_url,
    scan_bucket_usage,
)

from robot_crawler.db.engine import build_pg_dsn
from robot_crawler.db.migrations import ensure_schema as ensure_pg_schema
from robot_crawler.database.cephfs_scanner import scan_cephfs_and_register

# 路径逐级筛选：与表单「数据集」独立，可先用此处限定数据集以缩小候选项
_PATH_SEG_ANY = "(不限)"


def _rel_path_sql_for_hierarchy(dataset_anchor: str | None) -> str:
    """
    路径层级分段用的「逻辑路径」：去掉下载器常见前缀 hf_datasets/<repo_safe>/，
    避免限定数据集后第 1、2 段仍是 hf_datasets 与数据集名重复。
    未限定数据集或非该前缀时，仍按整段 file_name 分段。
    """
    if not (dataset_anchor or "").strip():
        return "file_name"
    # 与 HF 下载目录一致：.../hf_datasets/jxu124__OpenX-Embodiment/子集/...
    return (
        "CASE "
        "WHEN file_name LIKE 'hf_datasets/' || CAST(:_path_rel_anchor AS text) || '/%' "
        "THEN substring(file_name FROM (length('hf_datasets/' || CAST(:_path_rel_anchor AS text) || '/') + 1)::int) "
        "WHEN file_name = 'hf_datasets/' || CAST(:_path_rel_anchor AS text) THEN '' "
        "ELSE file_name END"
    )


def _fetch_path_segment_choices(
    engine,
    level: int,
    parents: list[str],
    dataset_anchor: str | None,
) -> list[str]:
    """按逻辑路径以 / 分段，返回第 level 段的去重取值（受上级已选段与可选 dataset 约束）。"""
    _ensure_storage_protocol_column(engine)
    rel = _rel_path_sql_for_hierarchy(dataset_anchor)
    w = ["file_name IS NOT NULL", "trim(file_name) <> ''"]
    params: dict[str, object] = {}
    if dataset_anchor:
        w.append("dataset_name = :_pdn")
        params["_pdn"] = dataset_anchor
        params["_path_rel_anchor"] = dataset_anchor.strip()
    for j, p in enumerate(parents, start=1):
        w.append(f"split_part(({rel}), '/', {j}) = :_pp{j}")
        params[f"_pp{j}"] = p
    w.append(f"NULLIF(trim(split_part(({rel}), '/', {level})), '') IS NOT NULL")
    sql = text(
        f"""
        SELECT DISTINCT trim(split_part(({rel}), '/', {level})) AS seg
        FROM datasets_catalog
        WHERE {" AND ".join(w)}
        ORDER BY 1
        LIMIT 800;
        """
    )
    with engine.connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [str(r[0]) for r in rows if r and r[0] is not None and str(r[0]).strip()]


def _render_path_hierarchy_filters(engine, dataset_names: list[str]) -> tuple[list[str], str | None]:
    """
    渲染级联路径段选择，返回 (已选连续路径段, 路径区限定数据集或 None)。
    dataset_names: 已去重的 dataset_name 列表（不含「全部」）。
    """
    st.subheader("路径层级筛选")
    st.caption(
        "自上而下逐级选择（如：子集目录 → 文件）。"
        "若已选「限定数据集」且路径形如 `hf_datasets/<数据集>/…`，会自动去掉前两段冗余前缀，从子集开始选。"
        "可与下方表单其它条件组合。"
    )
    anchor_choices = [_PATH_SEG_ANY] + dataset_names
    pa = st.selectbox("路径筛选 · 限定数据集（可选）", anchor_choices, key="path_filter_dataset_anchor")
    anchor = None if pa == _PATH_SEG_ANY else pa

    labels = [
        "第1段路径",
        "第2段（任务等）",
        "第3段",
        "第4段",
        "第5段",
        "第6段",
    ]
    path_parts: list[str] = []
    for i in range(1, 7):
        opts = _fetch_path_segment_choices(engine, i, path_parts, anchor)
        choices = [_PATH_SEG_ANY] + opts
        if i > 1 and not opts:
            break
        sk = f"path_seg_{i}"
        parent_sig = (anchor, tuple(path_parts))
        if st.session_state.get(f"{sk}_psig") != parent_sig:
            st.session_state[sk] = _PATH_SEG_ANY
            st.session_state[f"{sk}_psig"] = parent_sig
        cur = st.session_state.get(sk, _PATH_SEG_ANY)
        if cur not in choices:
            st.session_state[sk] = _PATH_SEG_ANY
            cur = _PATH_SEG_ANY
        sel = st.selectbox(labels[i - 1], choices, key=sk)
        if sel == _PATH_SEG_ANY:
            break
        path_parts.append(sel)
    return path_parts, anchor


@st.cache_resource
def get_rgw_client_resource():
    """缓存 boto3 客户端与当前可用端点，避免重复握手。"""
    return connect_rgw_from_env()


def _engine():
    dsn = build_pg_dsn(None)
    return create_engine(dsn)


@st.cache_resource
def get_engine():
    return _engine()


def _ensure_storage_protocol_column(engine) -> None:
    """
    看板侧的轻量级迁移：若旧环境中的 datasets_catalog 缺少 storage_protocol 列，则补上一列。

    之所以这里再做一层兜底，是为了在尚未通过 DataLakeManager.ensure_schema()
    初始化的情况下，直接运行 dashboard 也不会因为缺列而崩溃。
    """
    with engine.connect() as conn:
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
        conn.commit()


def load_summary(engine):
    _ensure_storage_protocol_column(engine)
    with engine.connect() as conn:
        row = (
            conn.execute(
                text(
                    """
                SELECT
                    COUNT(*) AS file_count,
                    COALESCE(SUM(file_size_bytes), 0) AS total_bytes,
                    COUNT(DISTINCT dataset_name) AS dataset_count
                FROM datasets_catalog;
                """
                )
            )
            .mappings()
            .first()
        )
    return row


def load_registry(engine):
    with engine.connect() as conn:
        try:
            df = pd.read_sql(
                text(
                    """
                    SELECT dataset_name,
                           storage_protocol,
                           total_size_bytes,
                           file_count,
                           hf_downloads,
                           hf_likes,
                           tags,
                           updated_at
                    FROM datasets_registry
                    ORDER BY updated_at DESC;
                    """
                ),
                conn,
            )
            return df
        except Exception:
            return pd.DataFrame()


def load_dataset_overview_from_catalog(engine) -> pd.DataFrame:
    """从 datasets_catalog 实时聚合数据集级概览（registry 可能为空/不同步）。"""
    _ensure_storage_protocol_column(engine)
    with engine.connect() as conn:
        df = pd.read_sql(
            text(
                """
                SELECT
                    dataset_name,
                    COUNT(*) AS file_count,
                    COALESCE(SUM(file_size_bytes), 0) AS total_size_bytes
                FROM datasets_catalog
                WHERE dataset_name IS NOT NULL AND dataset_name <> ''
                GROUP BY dataset_name
                ORDER BY total_size_bytes DESC;
                """
            ),
            conn,
        )
    return df


def load_catalog_filtered(engine, *, search: str = "", dataset: str = "全部", protocol: str = "全部"):
    _ensure_storage_protocol_column(engine)
    where = []
    params = {}
    if dataset and dataset != "全部":
        where.append("dataset_name = :dataset")
        params["dataset"] = dataset
    if protocol and protocol != "全部":
        where.append("COALESCE(storage_protocol,'s3') = :protocol")
        params["protocol"] = protocol
    if search:
        where.append("(file_name ILIKE :q OR s3_path ILIKE :q OR CAST(metadata AS TEXT) ILIKE :q)")
        params["q"] = f"%{search}%"
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    sql = text(
        f"""
        SELECT id, dataset_name, file_name, s3_path, file_size_bytes, download_status,
               COALESCE(storage_protocol,'s3') AS storage_protocol, metadata, created_at
        FROM datasets_catalog
        {clause}
        ORDER BY created_at DESC
        LIMIT 5000;
        """
    )
    with engine.connect() as conn:
        df = pd.read_sql(sql, conn, params=params)
    # 统一单位：GB（GiB）
    if "file_size_bytes" in df.columns:
        df["file_size_gb"] = (df["file_size_bytes"].fillna(0).astype(float) / (1024**3)).round(4)
    return df


def load_datasets(engine):
    _ensure_storage_protocol_column(engine)
    with engine.connect() as conn:
        df = pd.read_sql(
            text(
                """
                SELECT id,
                       dataset_name,
                       file_name,
                       s3_path,
                       file_size_bytes,
                       download_status,
                       metadata,
                       created_at,
                       COALESCE(storage_protocol, 's3') AS storage_protocol
                FROM datasets_catalog
                ORDER BY created_at DESC;
                """
            ),
            conn,
        )
    return df


def _code_for_selection(rows: pd.DataFrame) -> str:
    if rows.empty:
        return ""
    protos = sorted(set(rows["storage_protocol"].fillna("s3").astype(str).tolist()))
    paths = rows["s3_path"].astype(str).tolist()
    if len(set(protos)) > 1:
        return (
            "# 你同时选择了 cephfs 与 s3 资产，建议按协议拆分以获得最佳 IO。\n"
            "# 下面只给出路径列表：\n"
            f"paths = {json.dumps(paths, ensure_ascii=False, indent=2)}\n"
        )
    proto = protos[0]
    if proto == "cephfs":
        fs_paths = [p.replace("cephfs://", "") for p in paths]
        return (
            "import h5py\n"
            "from torch.utils.data import Dataset\n\n"
            f"file_paths = {json.dumps(fs_paths, ensure_ascii=False, indent=2)}\n\n"
            "class EmbodiedDataset(Dataset):\n"
            "    def __init__(self, paths):\n"
            "        self.paths = paths\n\n"
            "    def __len__(self):\n"
            "        return len(self.paths)\n\n"
            "    def __getitem__(self, idx):\n"
            "        with h5py.File(self.paths[idx], 'r') as f:\n"
            "            # TODO: 替换为你数据集对应的 key\n"
            "            keys = list(f.keys())\n"
            "        return keys\n"
        )
    # s3: 给出读取模板（用户补 endpoint/credentials）
    return (
        "import boto3\n\n"
        "# 以 s3://bucket/key 为单位读取；对大规模训练可用 s3fs/webdataset/fsspec。\n"
        f"uris = {json.dumps(paths, ensure_ascii=False, indent=2)}\n"
        "# TODO: 配置 endpoint_url / access_key / secret_key（Ceph RGW）\n"
        "client = boto3.client('s3', endpoint_url='http://<rgw-host>:7480')\n"
        "# 示例：下载到内存/临时文件\n"
        "for uri in uris:\n"
        "    bucket = uri.split('s3://',1)[1].split('/',1)[0]\n"
        "    key = uri.split('/',3)[-1]\n"
        "    # client.get_object(Bucket=bucket, Key=key)\n"
        "    pass\n"
    )


def _import_allowed_roots() -> list[str]:
    raw = (os.getenv("IMPORT_ALLOWED_ROOTS") or "/home/ubuntu").strip()
    roots = [s.strip() for s in raw.split(",") if s.strip()]
    return roots or ["/home/ubuntu"]


def _path_is_allowed(p: Path) -> bool:
    try:
        rp = p.expanduser().resolve()
    except Exception:
        rp = p
    for r in _import_allowed_roots():
        try:
            rr = Path(r).expanduser().resolve()
        except Exception:
            rr = Path(r)
        base = str(rr).rstrip("/") + "/"
        if str(rp) == str(rr) or str(rp).startswith(base):
            return True
    return False


def _import_path_entries(engine, *, user_id: str, kind: str, limit: int = 20) -> list[str]:
    u = (user_id or "").strip()[:64] or "default"
    k = (kind or "").strip()[:16] or "history"
    lim = max(1, min(200, int(limit)))
    with engine.connect() as conn:
        try:
            rows = conn.execute(
                text(
                    """
                    SELECT path
                    FROM import_path_entries
                    WHERE user_id = :u AND kind = :k
                    ORDER BY created_at DESC
                    LIMIT :lim;
                    """
                ),
                {"u": u, "k": k, "lim": lim},
            ).fetchall()
        except Exception:
            rows = conn.execute(
                text(
                    """
                    SELECT path
                    FROM import_path_entries
                    WHERE kind = :k
                    ORDER BY created_at DESC
                    LIMIT :lim;
                    """
                ),
                {"k": k, "lim": lim},
            ).fetchall()
    return [str(r[0]) for r in rows if r and r[0]]


def _import_path_add(engine, *, user_id: str, kind: str, path: str) -> None:
    p = (path or "").strip()
    if not p:
        return
    u = (user_id or "").strip()[:64] or "default"
    k = (kind or "").strip()[:16] or "history"
    with engine.connect() as conn:
        try:
            conn.execute(
                text(
                    """
                    INSERT INTO import_path_entries(user_id, kind, path, created_at)
                    VALUES (:u, :k, :p, NOW())
                    ON CONFLICT (user_id, kind, path)
                    DO UPDATE SET created_at = NOW();
                    """
                ),
                {"u": u, "k": k, "p": p},
            )
        except Exception:
            conn.execute(
                text(
                    """
                    INSERT INTO import_path_entries(kind, path, created_at)
                    VALUES (:k, :p, NOW())
                    ON CONFLICT (kind, path)
                    DO UPDATE SET created_at = NOW();
                    """
                ),
                {"k": k, "p": p},
            )
        conn.commit()


def _import_path_remove(engine, *, user_id: str, kind: str, path: str) -> None:
    p = (path or "").strip()
    if not p:
        return
    u = (user_id or "").strip()[:64] or "default"
    k = (kind or "").strip()[:16] or "history"
    with engine.connect() as conn:
        try:
            conn.execute(
                text(
                    """
                    DELETE FROM import_path_entries
                    WHERE user_id = :u AND kind = :k AND path = :p;
                    """
                ),
                {"u": u, "k": k, "p": p},
            )
        except Exception:
            conn.execute(
                text(
                    """
                    DELETE FROM import_path_entries
                    WHERE kind = :k AND path = :p;
                    """
                ),
                {"k": k, "p": p},
            )
        conn.commit()

def _st_rerun():
    try:
        # Streamlit >= 1.30
        getattr(st, "rerun")()
    except Exception:
        try:
            # Older versions
            getattr(st, "experimental_rerun")()
        except Exception:
            pass


def _password_strength_hint(pw: str) -> tuple[bool, list[str]]:
    s = pw or ""
    problems: list[str] = []
    if len(s) < 1:
        problems.append("不能为空")
    return (len(problems) == 0), problems

def _ensure_auth() -> bool:
    base = (os.getenv("AUTH_BASE_URL") or "").strip().rstrip("/")
    if not base:
        return True
    if "auth_state" not in st.session_state:
        st.session_state["auth_state"] = {"ok": False, "user": None}
    if "auth_session" not in st.session_state:
        st.session_state["auth_session"] = requests.Session()
    if "auth_view" not in st.session_state:
        st.session_state["auth_view"] = "login"
    sess: requests.Session = st.session_state["auth_session"]
    try:
        r = sess.get(f"{base}/auth/me", timeout=10)
        if r.status_code == 200:
            st.session_state["auth_state"] = {"ok": True, "user": r.json()}
            return True
    except Exception:
        pass
    st.markdown(
        """
        <style>
        .auth-wrap {max-width: 520px; margin: 36px auto 0 auto;}
        .auth-card {padding: 0; border: none; border-radius: 0; box-shadow: none; background: transparent;}
        .auth-title {font-size: 22px; font-weight: 700; margin: 0 0 4px 0;}
        .auth-sub {color: rgba(49, 51, 63, 0.65); margin: 0 0 18px 0;}
        </style>
        """,
        unsafe_allow_html=True,
    )
    st.markdown(
        '<div class="auth-wrap"><div class="auth-card">',
        unsafe_allow_html=True,
    )
    if st.session_state["auth_view"] == "login":
        st.markdown('<div class="auth-title">登录</div>', unsafe_allow_html=True)
        st.markdown('<div class="auth-sub">使用用户名或邮箱登录到数据中台</div>', unsafe_allow_html=True)
        try:
            csrf = sess.get(f"{base}/auth/csrf", timeout=10).json().get("csrf_token")
        except Exception:
            csrf = ""
        with st.form("auth_login_form", clear_on_submit=False):
            login = st.text_input("用户名", value="", key="login_login")
            password = st.text_input("密码", value="", type="password", key="login_password")
            remember = st.checkbox("记住我", value=True, key="login_remember")
            submitted = st.form_submit_button("登录", type="primary")
        if submitted:
            try:
                r = sess.post(
                    f"{base}/auth/login",
                    json={"login": login, "password": password, "remember_me": bool(remember), "csrf_token": csrf},
                    timeout=15,
                )
                if r.status_code == 200:
                    me = sess.get(f"{base}/auth/me", timeout=10).json()
                    st.session_state["auth_state"] = {"ok": True, "user": me}
                    st.success("登录成功。")
                    _st_rerun()
                else:
                    st.error("登录失败，请检查账号或密码。")
            except Exception as e:
                st.error(f"登录异常：{e}")
        a1, a2 = st.columns(2)
        with a1:
            if st.button("没有账号？注册", width="stretch", key="to_register"):
                st.session_state["auth_view"] = "register"
                _st_rerun()
        with a2:
            st.caption("")
    elif st.session_state["auth_view"] == "register":
        st.markdown('<div class="auth-title">注册</div>', unsafe_allow_html=True)
        st.markdown('<div class="auth-sub">创建账号后即可登录</div>', unsafe_allow_html=True)
        with st.form("auth_register_form", clear_on_submit=False):
            username = st.text_input("用户名", value="", key="reg_username")
            pw = st.text_input("密码", value="", type="password", key="reg_pw")
            pw2 = st.text_input("确认密码", value="", type="password", key="reg_pw2")
            ok_pw, tips = _password_strength_hint(pw)
            if pw:
                if ok_pw:
                    st.success("密码可用")
                else:
                    st.warning("密码" + "、".join(tips))
            else:
                st.caption("请输入密码。")
            reg = st.form_submit_button("注册", type="primary")
        if reg:
            username = (username or "").strip()
            if not username or not pw or not pw2:
                st.error("请填写用户名和密码。")
            elif pw != pw2:
                st.error("两次输入的密码不一致。")
            elif not ok_pw:
                st.error("密码强度不足：请按提示补齐要求。")
            else:
                try:
                    r = requests.post(
                        f"{base}/auth/register",
                        json={"username": username, "password": pw, "confirm_password": pw2},
                        timeout=20,
                    )
                    if r.status_code == 200:
                        st.success("注册成功。")
                        st.session_state["auth_view"] = "login"
                        _st_rerun()
                    else:
                        try:
                            detail = (r.json() or {}).get("detail")
                        except Exception:
                            detail = None
                        st.error(f"注册失败：{detail or r.text}")
                except Exception as e:
                    st.error(f"注册异常：{e}")
        if st.button("返回登录", width="stretch", key="back_login_1"):
            st.session_state["auth_view"] = "login"
            _st_rerun()
    st.markdown("</div></div>", unsafe_allow_html=True)
    return False


def main():
    st.set_page_config(page_title="具身数据中台", page_icon="🤖", layout="wide")
    engine = get_engine()
    ensure_pg_schema(engine)
    rgw = None
    try:
        rgw = get_rgw_client_resource()
    except Exception:
        rgw = None

    authed = _ensure_auth()
    if not authed:
        return

    with st.sidebar:
        st.title("🤖 具身数据中台")
        st.markdown("---")
        page = st.radio(
            "导航菜单",
            ["📍 总览仪表盘", "🔍 数据资产检索", "📥 自动化入库", "⚙️ 存储池状态"],
            key="nav_menu",
        )
        if "visitor_id" not in st.session_state:
            st.session_state["visitor_id"] = f"u_{uuid.uuid4().hex[:10]}"
        vid = st.text_input("用户标识", value=st.session_state["visitor_id"], key="visitor_id_input")
        st.session_state["visitor_id"] = (vid or "").strip()[:64] or st.session_state["visitor_id"]
        base_auth = (os.getenv("AUTH_BASE_URL") or "").strip().rstrip("/")
        if base_auth and st.button("退出登录"):
            try:
                sess: requests.Session = st.session_state.get("auth_session") or requests.Session()
                sess.post(f"{base_auth}/auth/logout", timeout=10)
            except Exception:
                pass
            st.session_state.pop("auth_state", None)
            st.session_state.pop("auth_session", None)
            _st_rerun()
        st.markdown("---")

    if page == "📍 总览仪表盘":
        st.header("📍 总览仪表盘")
        summary = load_summary(engine)
        c1, c2, c3 = st.columns(3)
        c1.metric("资产文件数", int(summary.get("file_count") or 0))
        c2.metric("数据集数量", int(summary.get("dataset_count") or 0))
        total_gb = float(summary.get("total_bytes") or 0) / (1024**3)
        c3.metric("总大小(GB)", f"{total_gb:,.4f}")
        st.subheader("数据集级总览")
        ov = load_dataset_overview_from_catalog(engine)
        if ov.empty:
            st.info("暂无数据集概览：`datasets_catalog` 中还没有资产记录。")
        else:
            # Vega-Lite 饼图：按 total_size_bytes 展示占比
            pie_df = ov.copy()
            pie_df["total_size_bytes"] = pie_df["total_size_bytes"].fillna(0).astype(int)
            pie_df["file_count"] = pie_df["file_count"].fillna(0).astype(int)
            pie_df["total_size_gb"] = pie_df["total_size_bytes"].astype(float) / (1024**3)
            pie_spec = {
                "mark": {"type": "arc", "innerRadius": 50},
                "encoding": {
                    "theta": {"field": "total_size_bytes", "type": "quantitative"},
                    "color": {"field": "dataset_name", "type": "nominal", "legend": {"title": "dataset_name"}},
                    "tooltip": [
                        {"field": "dataset_name", "type": "nominal"},
                        {"field": "file_count", "type": "quantitative"},
                        {
                            "field": "total_size_gb",
                            "type": "quantitative",
                            "title": "总大小(GB)",
                            "format": ",.4f",
                        },
                    ],
                },
            }
            st.vega_lite_chart(pie_df, pie_spec, width="stretch")

            ov_display = ov.assign(
                total_size_gb=(ov["total_size_bytes"].fillna(0).astype(float) / (1024**3)).round(6)
            )[["dataset_name", "file_count", "total_size_gb"]]
            st.dataframe(
                ov_display,
                width="stretch",
                hide_index=True,
                column_config={
                    "dataset_name": st.column_config.TextColumn("数据集"),
                    "file_count": st.column_config.NumberColumn("文件数", format="%d"),
                    "total_size_gb": st.column_config.NumberColumn(
                        "总大小(GB)",
                        format="%.6f",
                        help="按二进制吉字节计：1 GB = 1024³ 字节",
                    ),
                },
            )

    elif page == "🔍 数据资产检索":
        st.header("📄 文件列表 / 🔍 资产检索与分发")
        # 数据集下拉框必须来自 datasets_catalog（真实资产表）。
        # 若用 datasets_registry，可能为空/不同步，导致“无法筛选”或选项重复。
        _ensure_storage_protocol_column(engine)
        with engine.connect() as conn:
            ds_rows = conn.execute(
                text(
                    """
                    SELECT DISTINCT dataset_name
                    FROM datasets_catalog
                    WHERE dataset_name IS NOT NULL AND dataset_name <> ''
                    ORDER BY dataset_name ASC;
                    """
                )
            ).fetchall()
        dataset_values = [str(r[0]) for r in ds_rows if r and r[0] is not None]
        # 去重（避免数据里本身存在 "全部" 等同名项导致 selectbox 选不中）
        dataset_values = list(dict.fromkeys(dataset_values))
        datasets = ["全部"] + dataset_values

        path_parts, path_anchor_ds = _render_path_hierarchy_filters(engine, dataset_values)

        protocols = ["全部", "cephfs", "s3"]
        statuses = ["全部", "PENDING", "DOWNLOADING", "COMPLETED", "FAILED", "INGESTING", "INGESTED", "INGEST_FAILED", "SKIPPED"]

        with st.form("query_form", clear_on_submit=False):
            r1c1, r1c2, r1c3, r1c4 = st.columns([2, 1, 1, 1])
            with r1c1:
                q = st.text_input("查询(全文)", placeholder="匹配 file_name / URI / metadata…（ILIKE）")
            with r1c2:
                ds = st.selectbox("数据集(dataset_name)", datasets)
            with r1c3:
                proto = st.selectbox("存储协议(storage_protocol)", protocols)
            with r1c4:
                status = st.selectbox("状态(download_status)", statuses)

            r2c1, r2c2, r2c3 = st.columns([2, 1, 1])
            with r2c1:
                file_kw = st.text_input("文件名包含(file_name)", value="")
            with r2c2:
                min_b = st.number_input("最小大小(B)", min_value=0, value=0, step=1024)
            with r2c3:
                max_b = st.number_input("最大大小(B)", min_value=0, value=0, step=1024, help="0 表示不限制")

            path_prefix = st.text_input(
                "路径前缀(file_name)",
                value="",
                placeholder="例如 RoboTwin/beat_block_hammer/demo_clean/",
                help="等价于 SQL：file_name LIKE '前缀%'（自动拼接 %）",
            )

            submitted = st.form_submit_button("查询")

        # 构造 WHERE（在 SQL 层过滤，避免前端过滤大表）
        where = []
        params = {}
        if path_anchor_ds:
            where.append("dataset_name = :path_anchor_ds")
            params["path_anchor_ds"] = path_anchor_ds
        _prel = _rel_path_sql_for_hierarchy(path_anchor_ds)
        if path_anchor_ds:
            params["_path_rel_anchor"] = path_anchor_ds.strip()
        for idx, seg in enumerate(path_parts, start=1):
            where.append(f"split_part(({_prel}), '/', {idx}) = :pathpart{idx}")
            params[f"pathpart{idx}"] = seg
        if ds != "全部":
            where.append("dataset_name = :dataset")
            params["dataset"] = ds
        if proto != "全部":
            where.append("COALESCE(storage_protocol,'s3') = :protocol")
            params["protocol"] = proto
        if status != "全部":
            where.append("download_status = :status")
            params["status"] = status
        if q:
            where.append("(file_name ILIKE :q OR s3_path ILIKE :q OR CAST(metadata AS TEXT) ILIKE :q)")
            params["q"] = f"%{q}%"
        if file_kw:
            where.append("file_name ILIKE :fk")
            params["fk"] = f"%{file_kw}%"
        if min_b and int(min_b) > 0:
            where.append("(file_size_bytes >= :min_bytes)")
            params["min_bytes"] = int(min_b)
        if max_b and int(max_b) > 0:
            where.append("(file_size_bytes <= :max_bytes)")
            params["max_bytes"] = int(max_b)
        ppfx = (path_prefix or "").strip()
        if ppfx:
            where.append("file_name LIKE :path_prefix_like")
            params["path_prefix_like"] = ppfx.rstrip("/") + "%"

        clause = ("WHERE " + " AND ".join(where)) if where else ""
        sql = text(
            f"""
            SELECT id, dataset_name, file_name, s3_path, file_size_bytes, download_status,
                   COALESCE(storage_protocol,'s3') AS storage_protocol, metadata, created_at
            FROM datasets_catalog
            {clause}
            ORDER BY created_at DESC
            LIMIT 5000;
            """
        )
        with engine.connect() as conn:
            df = pd.read_sql(sql, conn, params=params)
        if "file_size_bytes" in df.columns:
            df["file_size_gb"] = (df["file_size_bytes"].fillna(0).astype(float) / (1024**3)).round(6)
        st.caption(f"共找到 {len(df)} 条资产（最多展示 5000）")
        event = st.dataframe(
            df[["id", "dataset_name", "file_name", "file_size_gb", "storage_protocol", "download_status"]],
            width="stretch",
            hide_index=True,
            on_select="rerun",
            selection_mode="multi-row",
            column_config={
                "file_size_gb": st.column_config.NumberColumn(
                    "大小(GB)",
                    format="%.6f",
                    help="1 GB = 1024³ 字节",
                ),
            },
        )
        idx = event.selection.rows if hasattr(event, "selection") else []
        if idx:
            picked = df.iloc[idx]
            st.markdown("---")
            render_download_dispatch(picked)

    elif page == "📥 自动化入库":
        st.header("📥 自动化入库（同步提取/扫描落库）")
        tab1, tab2, tab3 = st.tabs(["从 CephFS 扫描落库", "本地导入到 Ceph RGW", "从 Hugging Face 导入（占位）"])
        with tab1:
            cephfs_root = st.text_input("CephFS 挂载根目录", value=os.getenv("CEPHFS_ROOT", "/mnt/cephfs_data"))
            prefix = st.text_input("可选：子目录前缀", value="")
            fixed_name = st.text_input("可选：固定 dataset_name（留空则取第一层目录名）", value="")
            if st.button("开始扫描并落库"):
                with st.spinner("扫描中…"):
                    stats = scan_cephfs_and_register(
                        cephfs_root=cephfs_root,
                        prefix=prefix,
                        dataset_name_override=fixed_name,
                        extra_meta={"note": "streamlit ingestion"},
                    )
                st.success(f"完成：{stats}")
        with tab2:
            base = (os.getenv("IMPORT_SERVER_BASE_URL") or "").strip().rstrip("/")
            if not base:
                st.warning("未配置导入服务：请通过 start_midplatform 启动，或设置环境变量 IMPORT_SERVER_BASE_URL。")
            else:
                st.caption(f"导入服务：`{base}`")

                user_id = st.session_state.get("visitor_id") or "default"

                sub_a, sub_b = st.tabs(["客户端本地导入（上传）", "服务器路径导入（高级）"])

                with sub_a:
                    st.subheader("选择本地文件/目录")
                    c_fav = _import_path_entries(engine, user_id=user_id, kind="c_fav", limit=30)
                    c_hist = _import_path_entries(engine, user_id=user_id, kind="c_hist", limit=30)
                    c1, c2 = st.columns([2, 1])
                    with c1:
                        client_root_label = st.text_input("显示根目录名", value="local", key="client_root_label")
                    with c2:
                        client_root_pick = st.selectbox("收藏/历史", [""] + c_fav + c_hist, index=0, key="client_root_pick")
                        if client_root_pick:
                            st.session_state["client_root_label"] = client_root_pick

                    fixed_cephfs_root = "/home/ubuntu/cephfs/Robotdata"
                    try:
                        cephfs_dirs = sorted([p.name for p in Path(fixed_cephfs_root).iterdir() if p.is_dir()])
                    except Exception:
                        cephfs_dirs = []

                    with st.expander("CephFS 断点续传上传（推荐）", expanded=True):
                        st.caption(f"直写到 CephFS：`{fixed_cephfs_root}`（不中台落盘缓存；支持断点续传）")
                        components.html(
                            f"""
                            <div style="font-family: ui-sans-serif, system-ui; padding: 10px 4px;">
                              <div style="display:flex; gap: 10px; flex-wrap: wrap; align-items: end;">
                                <div style="min-width: 260px;">
                                  <div style="font-size: 13px; color: rgba(49, 51, 63, 0.7); margin-bottom: 6px;">选择文件</div>
                                  <input id="rb_file" type="file" />
                                </div>
                                <div>
                                  <div style="font-size: 13px; color: rgba(49, 51, 63, 0.7); margin-bottom: 6px;">dataset_name</div>
                                  <input id="rb_ds" type="text" value="local_import" style="width: 220px;" />
                                </div>
                                <div>
                                  <div style="font-size: 13px; color: rgba(49, 51, 63, 0.7); margin-bottom: 6px;">保存到</div>
                                  <select id="rb_mode" style="width: 180px;">
                                    <option value="root">根目录</option>
                                    <option value="existing">选择已有文件夹</option>
                                    <option value="new">新建文件夹</option>
                                  </select>
                                </div>
                                <div id="rb_existing_wrap" style="display:none;">
                                  <div style="font-size: 13px; color: rgba(49, 51, 63, 0.7); margin-bottom: 6px;">选择文件夹</div>
                                  <select id="rb_existing" style="width: 240px;"></select>
                                </div>
                                <div id="rb_new_wrap" style="display:none;">
                                  <div style="font-size: 13px; color: rgba(49, 51, 63, 0.7); margin-bottom: 6px;">文件夹名称</div>
                                  <input id="rb_newdir" type="text" value="" style="width: 240px;" />
                                </div>
                              </div>

                              <div style="display:flex; gap: 10px; flex-wrap: wrap; margin-top: 12px; align-items: center;">
                                <button id="rb_start" style="padding: 6px 12px;">开始上传/续传</button>
                                <button id="rb_pause" style="padding: 6px 12px;">暂停</button>
                                <button id="rb_abort" style="padding: 6px 12px;">放弃</button>
                                <progress id="rb_prog" value="0" max="1" style="flex:1; min-width: 240px; height: 14px;"></progress>
                                <div id="rb_pct" style="min-width: 92px; text-align: right;">0%</div>
                              </div>
                              <div id="rb_status" style="margin-top: 10px; font-size: 13px; color: rgba(49, 51, 63, 0.85); white-space: pre-wrap;"></div>
                            </div>

                            <script>
                              const BASE = {json.dumps(base)};
                              const DIRS = {json.dumps(cephfs_dirs, ensure_ascii=False)};
                              const CHUNK_SIZE = 8 * 1024 * 1024;
                              const MAX_RETRY = 8;
                              const fileEl = document.getElementById('rb_file');
                              const dsEl = document.getElementById('rb_ds');
                              const modeEl = document.getElementById('rb_mode');
                              const existingWrap = document.getElementById('rb_existing_wrap');
                              const existingEl = document.getElementById('rb_existing');
                              const newWrap = document.getElementById('rb_new_wrap');
                              const newEl = document.getElementById('rb_newdir');
                              const startEl = document.getElementById('rb_start');
                              const pauseEl = document.getElementById('rb_pause');
                              const abortEl = document.getElementById('rb_abort');
                              const progEl = document.getElementById('rb_prog');
                              const pctEl = document.getElementById('rb_pct');
                              const statusEl = document.getElementById('rb_status');

                              let paused = false;
                              let inflight = false;

                              function setStatus(s) {{
                                statusEl.textContent = s || '';
                              }}

                              function renderDirs() {{
                                existingEl.innerHTML = '';
                                const opt0 = document.createElement('option');
                                opt0.value = '';
                                opt0.textContent = '';
                                existingEl.appendChild(opt0);
                                for (const d of DIRS) {{
                                  const opt = document.createElement('option');
                                  opt.value = d;
                                  opt.textContent = d;
                                  existingEl.appendChild(opt);
                                }}
                              }}

                              function onMode() {{
                                const m = modeEl.value;
                                existingWrap.style.display = (m === 'existing') ? 'block' : 'none';
                                newWrap.style.display = (m === 'new') ? 'block' : 'none';
                              }}

                              function currentSubdir() {{
                                const m = modeEl.value;
                                if (m === 'existing') return (existingEl.value || '').trim();
                                if (m === 'new') return (newEl.value || '').trim();
                                return '';
                              }}

                              function fingerprint(file, ds, subdir) {{
                                return ['cephfs', BASE, file.name, String(file.size), String(file.lastModified || 0), ds, subdir].join('|');
                              }}

                              async function sleep(ms) {{
                                return new Promise(r => setTimeout(r, ms));
                              }}

                              async function fetchJson(url, init) {{
                                const r = await fetch(url, init);
                                const txt = await r.text();
                                let data = null;
                                try {{ data = txt ? JSON.parse(txt) : null; }} catch (e) {{ data = txt; }}
                                return {{ ok: r.ok, status: r.status, data }};
                              }}

                              async function ensureUploadId(file, ds, subdir) {{
                                const key = fingerprint(file, ds, subdir);
                                let uploadId = localStorage.getItem(key) || '';
                                if (uploadId) {{
                                  const st = await fetchJson(`${{BASE}}/upload/cephfs/${{uploadId}}/status`, {{ method: 'GET' }});
                                  if (st.ok) {{
                                    return {{ key, uploadId, received: st.data.received_bytes || 0, total: st.data.total_size || file.size }};
                                  }}
                                  localStorage.removeItem(key);
                                  uploadId = '';
                                }}

                                const init = await fetchJson(`${{BASE}}/upload/cephfs/init`, {{
                                  method: 'POST',
                                  headers: {{ 'Content-Type': 'application/json' }},
                                  body: JSON.stringify({{
                                    filename: file.name,
                                    total_size: file.size,
                                    dataset_name: ds,
                                    subdir: subdir,
                                    last_modified_ms: (file.lastModified || 0),
                                    sha256: ''
                                  }})
                                }});
                                if (!init.ok) {{
                                  throw new Error(`init failed (${{init.status}}): ${{JSON.stringify(init.data)}}`);
                                }}
                                uploadId = init.data.upload_id;
                                localStorage.setItem(key, uploadId);
                                return {{ key, uploadId, received: init.data.received_bytes || 0, total: init.data.total_size || file.size }};
                              }}

                              async function uploadLoop(file, ds, subdir) {{
                                const {{ key, uploadId, received, total }} = await ensureUploadId(file, ds, subdir);
                                let offset = received || 0;
                                if (offset > total) offset = 0;

                                setStatus(`upload_id=${{uploadId}}\\n已上传：${{offset}} / ${{total}} bytes`);
                                progEl.max = total || 1;
                                progEl.value = offset;
                                pctEl.textContent = `${{Math.floor((offset / (total || 1)) * 100)}}%`;

                                while (offset < total) {{
                                  if (paused) break;
                                  const end = Math.min(offset + CHUNK_SIZE, total);
                                  const blob = file.slice(offset, end);
                                  let attempt = 0;
                                  while (true) {{
                                    try {{
                                      const r = await fetch(`${{BASE}}/upload/cephfs/${{uploadId}}/chunk?offset=${{offset}}`, {{
                                        method: 'PUT',
                                        headers: {{ 'Content-Type': 'application/octet-stream' }},
                                        body: blob
                                      }});
                                      if (r.status === 409) {{
                                        const t = await r.text();
                                        let d = null;
                                        try {{ d = t ? JSON.parse(t) : null; }} catch (e) {{ d = null; }}
                                        const cur = (d && d.detail && d.detail.current_size) ? d.detail.current_size : null;
                                        if (typeof cur === 'number' && cur >= 0) {{
                                          offset = cur;
                                          break;
                                        }}
                                        throw new Error(`offset conflict: ${{t}}`);
                                      }}
                                      if (!r.ok) {{
                                        const t = await r.text();
                                        throw new Error(`chunk failed (${{r.status}}): ${{t}}`);
                                      }}
                                      offset = end;
                                      progEl.value = offset;
                                      pctEl.textContent = `${{Math.floor((offset / (total || 1)) * 100)}}%`;
                                      setStatus(`upload_id=${{uploadId}}\\n已上传：${{offset}} / ${{total}} bytes`);
                                      break;
                                    }} catch (e) {{
                                      attempt += 1;
                                      if (attempt > MAX_RETRY) throw e;
                                      const wait = Math.min(8000, 250 * Math.pow(2, attempt));
                                      setStatus(`upload_id=${{uploadId}}\\n网络波动，重试 ${{attempt}}/${{MAX_RETRY}}，等待 ${{wait}}ms\\n已上传：${{offset}} / ${{total}} bytes`);
                                      await sleep(wait);
                                      const st = await fetchJson(`${{BASE}}/upload/cephfs/${{uploadId}}/status`, {{ method: 'GET' }});
                                      if (st.ok) {{
                                        offset = st.data.received_bytes || offset;
                                        progEl.value = offset;
                                        pctEl.textContent = `${{Math.floor((offset / (total || 1)) * 100)}}%`;
                                      }}
                                    }}
                                  }}
                                }}

                                if (paused) {{
                                  setStatus(`已暂停。upload_id=${{uploadId}}\\n可再次点击“开始上传/续传”继续。`);
                                  return;
                                }}

                                const done = await fetchJson(`${{BASE}}/upload/cephfs/${{uploadId}}/complete`, {{
                                  method: 'POST',
                                  headers: {{ 'Content-Type': 'application/json' }},
                                  body: JSON.stringify({{ sha256: '' }})
                                }});
                                if (!done.ok) {{
                                  throw new Error(`complete failed (${{done.status}}): ${{JSON.stringify(done.data)}}`);
                                }}
                                localStorage.removeItem(key);
                                progEl.value = total || 1;
                                pctEl.textContent = `100%`;
                                setStatus(`完成：${{done.data.final_path || ''}}\\nupload_id=${{uploadId}}`);
                              }}

                              renderDirs();
                              onMode();
                              modeEl.addEventListener('change', onMode);

                              pauseEl.addEventListener('click', () => {{
                                paused = true;
                              }});

                              abortEl.addEventListener('click', async () => {{
                                const file = fileEl.files && fileEl.files[0];
                                if (!file) return;
                                const ds = (dsEl.value || 'local_import').trim() || 'local_import';
                                const subdir = currentSubdir();
                                const key = fingerprint(file, ds, subdir);
                                const uploadId = localStorage.getItem(key) || '';
                                if (uploadId) {{
                                  await fetchJson(`${{BASE}}/upload/cephfs/${{uploadId}}/abort`, {{ method: 'POST' }});
                                  localStorage.removeItem(key);
                                  setStatus(`已放弃：upload_id=${{uploadId}}`);
                                }}
                              }});

                              startEl.addEventListener('click', async () => {{
                                if (inflight) return;
                                const file = fileEl.files && fileEl.files[0];
                                if (!file) {{
                                  setStatus('请先选择文件。');
                                  return;
                                }}
                                const ds = (dsEl.value || 'local_import').trim() || 'local_import';
                                const subdir = currentSubdir();
                                paused = false;
                                inflight = true;
                                try {{
                                  await uploadLoop(file, ds, subdir);
                                }} catch (e) {{
                                  setStatus(String(e && e.message ? e.message : e));
                                }} finally {{
                                  inflight = false;
                                }}
                              }});
                            </script>
                            """,
                            height=260,
                        )

                    files = st.file_uploader(
                        "选择文件（目录请打包为 zip / tar.gz 后选择）",
                        accept_multiple_files=True,
                        key="client_upload_files",
                    )
                    if files:
                        preview_paths: list[str] = []
                        for f in files:
                            n = str(getattr(f, "name", "") or "")
                            low = n.lower()
                            if low.endswith(".zip"):
                                try:
                                    z = zipfile.ZipFile(io.BytesIO(f.getbuffer()))
                                    for info in z.infolist():
                                        if info.is_dir():
                                            continue
                                        preview_paths.append(str(info.filename).replace("\\", "/"))
                                except Exception:
                                    preview_paths.append(Path(n).name)
                            elif low.endswith(".tar") or low.endswith(".tar.gz") or low.endswith(".tgz"):
                                try:
                                    t = tarfile.open(fileobj=f, mode="r:*")
                                    for m in t.getmembers():
                                        if m.isdir():
                                            continue
                                        preview_paths.append(str(m.name).replace("\\", "/"))
                                except Exception:
                                    preview_paths.append(Path(n).name)
                            else:
                                preview_paths.append(Path(n).name)

                        preview_paths = [p.strip().lstrip("/") for p in preview_paths if p and p.strip()]
                        if "client_tree_prefix" not in st.session_state:
                            st.session_state["client_tree_prefix"] = ""
                        prefix = (st.session_state["client_tree_prefix"] or "").strip().strip("/")
                        base_prefix = prefix + "/" if prefix else ""
                        children: dict[str, dict] = {}
                        for p in preview_paths:
                            if not p.startswith(base_prefix):
                                continue
                            rest = p[len(base_prefix) :]
                            if not rest:
                                continue
                            head = rest.split("/", 1)[0]
                            is_dir = "/" in rest
                            if head not in children:
                                children[head] = {"name": head, "type": "dir" if is_dir else "file", "count": 0}
                            children[head]["count"] += 1

                        st.caption(f"当前位置：`{client_root_label}/{prefix}`" if prefix else f"当前位置：`{client_root_label}`")
                        show_files = st.checkbox("显示文件", value=False, key="client_tree_show_files")
                        vals = list(children.values())
                        if not show_files:
                            vals = [x for x in vals if x.get("type") == "dir"]
                        rows = sorted(vals, key=lambda x: (x["type"] != "dir", x["name"].lower()))
                        if rows:
                            dfc = pd.DataFrame(rows)
                            evc = st.dataframe(dfc[["name", "type", "count"]], width="stretch", hide_index=True, on_select="rerun", selection_mode="single-row", key="client_tree_table")
                            sel = evc.selection.rows if hasattr(evc, "selection") else []
                        else:
                            sel = []
                            st.info("没有更多子目录。")

                        chosen = ""
                        chosen_is_dir = False
                        if sel and rows:
                            rr = int(sel[0])
                            if 0 <= rr < len(rows):
                                chosen = str(rows[rr]["name"])
                                chosen_is_dir = str(rows[rr]["type"]) == "dir"

                        b_up, b_in = st.columns([1, 1])
                        with b_up:
                            if st.button("上级", width="stretch", disabled=not bool(prefix), key="client_tree_up"):
                                st.session_state["client_tree_prefix"] = "/".join(prefix.split("/")[:-1])
                        with b_in:
                            if st.button("展开", width="stretch", disabled=not (chosen and chosen_is_dir), key="client_tree_in"):
                                st.session_state["client_tree_prefix"] = (prefix + "/" + chosen).strip("/")

                        st.markdown("---")

                        with st.form("client_import_form", clear_on_submit=False):
                            proto = st.radio("存储协议", ["auto", "s3", "cephfs"], horizontal=True, index=0, key="client_import_proto")
                            fixed_cephfs_root = "/home/ubuntu/cephfs/Robotdata"
                            dataset_name = st.text_input("dataset_name", value="local_import", key="client_import_dataset_name")
                            if proto == "cephfs":
                                st.caption(f"CephFS 保存路径：`{fixed_cephfs_root}`")
                                folder_mode = st.radio("保存到", ["根目录", "选择已有文件夹", "新建文件夹"], horizontal=True, index=0, key="cephfs_folder_mode")
                                cephfs_subdir = ""
                                if folder_mode == "选择已有文件夹":
                                    try:
                                        dirs = sorted([p.name for p in Path(fixed_cephfs_root).iterdir() if p.is_dir()])
                                    except Exception:
                                        dirs = []
                                    if dirs:
                                        cephfs_subdir = st.selectbox("选择文件夹", [""] + dirs, index=0, key="cephfs_existing_dir")
                                    else:
                                        st.info("未找到可选文件夹。")
                                elif folder_mode == "新建文件夹":
                                    cephfs_subdir = st.text_input("文件夹名称", value=dataset_name, key="cephfs_new_dir").strip()

                            bucket = (os.getenv("CEPH_BUCKET") or "robotics-datasets").strip() or "robotics-datasets"
                            concurrency = 2
                            retry_limit = 5
                            mbps = 0.0
                            rollback = False
                            with st.expander("高级设置", expanded=False):
                                if proto in ("auto", "s3"):
                                    bucket = st.text_input("S3 bucket", value=bucket, key="client_import_bucket_adv")
                                concurrency = st.number_input("并发数", min_value=1, max_value=64, value=2, step=1, key="client_import_concurrency_adv")
                                retry_limit = st.number_input("重试次数", min_value=0, max_value=30, value=5, step=1, key="client_import_retry_adv")
                                mbps = st.number_input("限速(MiB/s，0=不限)", min_value=0.0, value=0.0, step=1.0, key="client_import_mbps_adv")
                                rollback = st.checkbox("失败回滚", value=False, key="client_import_rollback_adv")

                            submitted = st.form_submit_button("保存到存储", type="primary")

                        if submitted:
                            task_tmp = Path("/tmp/robot_crawler_client_uploads") / user_id / uuid.uuid4().hex[:12]
                            task_tmp.mkdir(parents=True, exist_ok=True)

                            server_sources: list[str] = []
                            for f in files:
                                name = str(getattr(f, "name", "") or "")
                                low = name.lower()
                                f.seek(0)
                                if low.endswith(".zip"):
                                    dest = task_tmp / (Path(name).stem or "archive")
                                    dest.mkdir(parents=True, exist_ok=True)
                                    z = zipfile.ZipFile(f)
                                    for info in z.infolist():
                                        if info.is_dir():
                                            continue
                                        rel = str(info.filename).replace("\\", "/").lstrip("/")
                                        outp = (dest / rel).resolve()
                                        if not str(outp).startswith(str(dest.resolve()).rstrip("/") + "/"):
                                            continue
                                        outp.parent.mkdir(parents=True, exist_ok=True)
                                        with z.open(info) as src, open(outp, "wb") as dst:
                                            shutil.copyfileobj(src, dst, length=8*1024*1024)
                                    server_sources.append(str(dest))
                                elif low.endswith(".tar") or low.endswith(".tar.gz") or low.endswith(".tgz"):
                                    dest = task_tmp / (Path(name).stem or "archive")
                                    dest.mkdir(parents=True, exist_ok=True)
                                    t = tarfile.open(fileobj=f, mode="r:*")
                                    for m in t.getmembers():
                                        if m.isdir():
                                            continue
                                        rel = str(m.name).replace("\\", "/").lstrip("/")
                                        outp = (dest / rel).resolve()
                                        if not str(outp).startswith(str(dest.resolve()).rstrip("/") + "/"):
                                            continue
                                        outp.parent.mkdir(parents=True, exist_ok=True)
                                        src = t.extractfile(m)
                                        if src is None:
                                            continue
                                        with src as s, open(outp, "wb") as dst:
                                            shutil.copyfileobj(s, dst, length=8*1024*1024)
                                    server_sources.append(str(dest))
                                else:
                                    dst = task_tmp / Path(name).name
                                    with open(dst, "wb") as out:
                                        shutil.copyfileobj(f, out, length=8*1024*1024)
                                    server_sources.append(str(dst))

                            payload = {
                                "dataset_name": dataset_name,
                                "sources": server_sources,
                                "storage_protocol": proto,
                                "bucket": bucket if proto != "cephfs" else "",
                                "target_prefix": (cephfs_subdir if proto == "cephfs" else dataset_name),
                                "cephfs_root": fixed_cephfs_root if proto == "cephfs" else "",
                                "concurrency": int(concurrency),
                                "retry_limit": int(retry_limit),
                                "bytes_per_sec_limit": int(float(mbps) * 1024 * 1024),
                                "rollback_on_failure": bool(rollback),
                            }
                            try:
                                r = requests.post(f"{base}/import/tasks", json=payload, timeout=60)
                                r.raise_for_status()
                                tid = (r.json() or {}).get("task_id")
                            except Exception as e:
                                st.error(f"创建任务失败：{e}")
                            else:
                                _import_path_add(engine, user_id=user_id, kind="c_hist", path=client_root_label)
                                st.success(f"已创建任务：{tid}")
                    else:
                        st.info("请先选择文件或压缩包。")

                with sub_b:
                    st.subheader("服务器路径导入")
                    favorites = _import_path_entries(engine, user_id=user_id, kind="favorite", limit=30)
                    history = _import_path_entries(engine, user_id=user_id, kind="history", limit=30)

                    roots = _import_allowed_roots()
                    if "import_browser_root" not in st.session_state:
                        st.session_state["import_browser_root"] = roots[0]
                    if "import_browser_dir" not in st.session_state:
                        st.session_state["import_browser_dir"] = st.session_state["import_browser_root"]
                    if "server_import_sources" not in st.session_state:
                        st.session_state["server_import_sources"] = []

                    r1, r2 = st.columns([1, 1])
                    with r1:
                        root_sel = st.selectbox(
                            "根目录",
                            roots,
                            index=max(0, roots.index(st.session_state["import_browser_root"]))
                            if st.session_state["import_browser_root"] in roots
                            else 0,
                        )
                    with r2:
                        fav_sel = st.selectbox("收藏", [""] + favorites, index=0, key="fav_sel")

                    if root_sel != st.session_state["import_browser_root"]:
                        st.session_state["import_browser_root"] = root_sel
                        st.session_state["import_browser_dir"] = root_sel
                    if fav_sel:
                        st.session_state["import_browser_dir"] = fav_sel

                    cur_dir = st.text_input("当前目录", value=st.session_state["import_browser_dir"], key="import_browser_dir_input")
                    p_cur = Path(cur_dir).expanduser()
                    try:
                        rp_cur = p_cur.resolve()
                    except Exception:
                        rp_cur = p_cur
                    if _path_is_allowed(rp_cur) and rp_cur.exists() and rp_cur.is_dir():
                        st.session_state["import_browser_dir"] = str(rp_cur)
                    else:
                        rp_cur = Path(st.session_state["import_browser_dir"]).expanduser()
                        try:
                            rp_cur = rp_cur.resolve()
                        except Exception:
                            pass

                    entries = []
                    try:
                        for child in sorted(rp_cur.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                            try:
                                stt = child.stat()
                                size = int(stt.st_size)
                                mtime = int(stt.st_mtime)
                            except Exception:
                                size = 0
                                mtime = 0
                            entries.append(
                                {
                                    "name": child.name,
                                    "type": "dir" if child.is_dir() else "file",
                                    "size_mb": round(float(size) / (1024**2), 3),
                                    "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime)) if mtime else "",
                                    "path": str(child),
                                }
                            )
                    except Exception as e:
                        st.error(f"读取目录失败：{e}")
                        entries = []

                    df_entries = pd.DataFrame(entries)
                    if not df_entries.empty:
                        event2 = st.dataframe(
                            df_entries[["name", "type", "size_mb", "mtime"]],
                            width="stretch",
                            hide_index=True,
                            on_select="rerun",
                            selection_mode="single-row",
                            key="import_browser_table",
                        )
                        sel_rows = event2.selection.rows if hasattr(event2, "selection") else []
                    else:
                        sel_rows = []
                        st.info("目录为空或无权限。")

                    selected_path = ""
                    selected_is_dir = False
                    if sel_rows:
                        rr = int(sel_rows[0])
                        if 0 <= rr < len(df_entries):
                            selected_path = str(df_entries.iloc[rr]["path"])
                            selected_is_dir = str(df_entries.iloc[rr]["type"]) == "dir"

                    b1, b2, b3, b4, b5 = st.columns(5)
                    with b1:
                        if st.button("上级", width="stretch", key="srv_up"):
                            parent = str(rp_cur.parent)
                            if _path_is_allowed(Path(parent)) and Path(parent).exists():
                                st.session_state["import_browser_dir"] = parent
                    with b2:
                        if st.button("进入", width="stretch", disabled=not (selected_path and selected_is_dir), key="srv_in"):
                            st.session_state["import_browser_dir"] = selected_path
                    with b3:
                        if st.button("添加", width="stretch", disabled=not bool(selected_path), key="srv_add"):
                            st.session_state["server_import_sources"] = list(st.session_state["server_import_sources"]) + [selected_path]
                            _import_path_add(engine, user_id=user_id, kind="history", path=selected_path)
                    with b4:
                        if st.button("收藏", width="stretch", disabled=not bool(selected_path), key="srv_fav"):
                            _import_path_add(engine, user_id=user_id, kind="favorite", path=selected_path)
                    with b5:
                        if st.button("取消收藏", width="stretch", disabled=not bool(selected_path), key="srv_unfav"):
                            _import_path_remove(engine, user_id=user_id, kind="favorite", path=selected_path)

                    if selected_path:
                        rel = Path(selected_path).name
                        try:
                            rel = str(Path(selected_path).resolve().relative_to(Path(st.session_state["import_browser_root"]).resolve()))
                        except Exception:
                            rel = Path(selected_path).name
                        readable = os.access(selected_path, os.R_OK)
                        writable = os.access(selected_path, os.W_OK)
                        st.caption(f"已选：`{rel}` · readable={readable} · writable={writable}")

                    if history:
                        hist_sel = st.selectbox("历史", [""] + history, index=0, key="hist_sel")
                        if hist_sel:
                            st.session_state["server_import_sources"] = list(st.session_state["server_import_sources"]) + [hist_sel]

                    st.markdown("---")
                    proto = st.radio("存储协议", ["auto", "s3", "cephfs"], horizontal=True, index=0, key="srv_import_proto")
                    fixed_cephfs_root = "/home/ubuntu/cephfs/Robotdata"
                    cephfs_subdir = ""
                    if proto == "cephfs":
                        cephfs_root2 = fixed_cephfs_root
                        st.caption(f"CephFS 保存路径：`{fixed_cephfs_root}`")
                        folder_mode = st.radio("保存到", ["根目录", "选择已有文件夹", "新建文件夹"], horizontal=True, index=0, key="srv_cephfs_folder_mode")
                        if folder_mode == "选择已有文件夹":
                            try:
                                dirs = sorted([p.name for p in Path(fixed_cephfs_root).iterdir() if p.is_dir()])
                            except Exception:
                                dirs = []
                            if dirs:
                                cephfs_subdir = st.selectbox("选择文件夹", [""] + dirs, index=0, key="srv_cephfs_existing_dir")
                            else:
                                st.info("未找到可选文件夹。")
                        elif folder_mode == "新建文件夹":
                            cephfs_subdir = st.text_input("文件夹名称", value="local_import", key="srv_cephfs_new_dir").strip()
                    else:
                        cephfs_root2 = st.text_input("CephFS Root", value=os.getenv("CEPHFS_ROOT", fixed_cephfs_root), disabled=(proto == "s3"), key="srv_import_cephfs_root")

                    dataset_name = st.text_input("dataset_name", value="local_import", key="srv_import_dataset_name")
                    show_list = []
                    for p in list(st.session_state.get("server_import_sources") or []):
                        try:
                            show_list.append(str(Path(p).resolve().relative_to(Path(st.session_state["import_browser_root"]).resolve())))
                        except Exception:
                            show_list.append(Path(p).name)
                    st.text_area("已选路径（显示）", value="\n".join(show_list), height=120, disabled=True, key="srv_selected_display")
                    bucket = (os.getenv("CEPH_BUCKET") or "robotics-datasets").strip() or "robotics-datasets"
                    concurrency = 2
                    retry_limit = 5
                    mbps = 0.0
                    rollback = False
                    manual = ""
                    with st.expander("高级设置", expanded=False):
                        if proto in ("auto", "s3"):
                            bucket = st.text_input("S3 bucket", value=bucket, key="srv_import_bucket_adv")
                        manual = st.text_area("手动输入服务器路径（每行一个）", value="", height=80, key="srv_manual_sources")
                        concurrency = st.number_input("并发数", min_value=1, max_value=64, value=2, step=1, key="srv_import_concurrency_adv")
                        retry_limit = st.number_input("重试次数", min_value=0, max_value=30, value=5, step=1, key="srv_import_retry_adv")
                        mbps = st.number_input("限速(MiB/s，0=不限)", min_value=0.0, value=0.0, step=1.0, key="srv_import_mbps_adv")
                        rollback = st.checkbox("失败回滚", value=False, key="srv_import_rollback_adv")
                        if st.button("测试连接", width="stretch", key="srv_test"):
                            payload = {"storage_protocol": proto, "bucket": bucket, "cephfs_root": cephfs_root2}
                            try:
                                r = requests.post(f"{base}/import/protocols/test", json=payload, timeout=15)
                                st.json(r.json())
                            except Exception as e:
                                st.error(f"测试失败：{e}")

                    if st.button("保存到存储", type="primary", width="stretch", key="srv_submit"):
                        sources = list(st.session_state.get("server_import_sources") or [])
                        sources += [x.strip() for x in (manual or "").splitlines() if x.strip()]
                        sources = [x for x in sources if x]
                        if not sources:
                            st.error("请至少提供一个本地路径。")
                        else:
                            payload = {
                                "dataset_name": dataset_name,
                                "sources": sources,
                                "storage_protocol": proto,
                                "bucket": bucket if proto != "cephfs" else "",
                                "target_prefix": (cephfs_subdir if proto == "cephfs" else dataset_name),
                                "cephfs_root": fixed_cephfs_root if proto == "cephfs" else (cephfs_root2 if proto != "s3" else ""),
                                "concurrency": int(concurrency),
                                "retry_limit": int(retry_limit),
                                "bytes_per_sec_limit": int(float(mbps) * 1024 * 1024),
                                "rollback_on_failure": bool(rollback),
                            }
                            try:
                                r = requests.post(f"{base}/import/tasks", json=payload, timeout=60)
                                r.raise_for_status()
                                tid = (r.json() or {}).get("task_id")
                            except Exception as e:
                                st.error(f"创建任务失败：{e}")
                            else:
                                st.success(f"已创建任务：{tid}")

                st.markdown("---")
                try:
                    r = requests.get(f"{base}/import/tasks", params={"limit": 50}, timeout=15)
                    r.raise_for_status()
                    tasks = r.json() or []
                except Exception as e:
                    st.error(f"获取任务列表失败：{e}")
                    tasks = []
                if tasks:
                    st.dataframe(pd.DataFrame(tasks), width="stretch", hide_index=True)
                    pick = st.selectbox("查看任务", [t["task_id"] for t in tasks], index=0, key="pick_import_task")
                    cols = st.columns(2)
                    with cols[0]:
                        if st.button("取消任务", width="stretch", key="cancel_import"):
                            try:
                                requests.post(f"{base}/import/tasks/{pick}/cancel", timeout=10)
                            except Exception:
                                pass
                    with cols[1]:
                        if st.button("继续/重试", width="stretch", key="resume_import"):
                            try:
                                requests.post(f"{base}/import/tasks/{pick}/resume", timeout=10)
                            except Exception:
                                pass

                    try:
                        td = requests.get(f"{base}/import/tasks/{pick}", timeout=10).json()
                        logs = requests.get(f"{base}/import/tasks/{pick}/logs", params={"limit": 200}, timeout=10).json()
                    except Exception:
                        td, logs = None, []
                    if td:
                        st.json(td)
                    if logs:
                        st.text_area("日志", value="\n".join([f"[{x.get('level')}] {x.get('message')}" for x in logs]), height=220, key="import_logs_area")
                else:
                    st.info("暂无导入任务。")

        with tab3:
            st.info("HF 导入会调用项目内的 ingestion 逻辑（后续在统一 DB 层实现）。当前建议仍通过 Gradio/CLI 步骤 1 信息增强 + 入队下载。")

    elif page == "⚙️ 存储池状态":
        st.header("⚙️ 存储池状态（RGW / Bucket）")
        if rgw is None:
            st.warning("未能连接 RGW（请检查 CEPH_* 环境变量）。")
            return
        client, endpoint = rgw
        st.write(f"当前 RGW 端点: {endpoint}")
        bucket = os.getenv("CEPH_BUCKET", "robotics-datasets")
        ok, err = head_bucket_status(client, bucket)
        st.write({"bucket": bucket, "ok": ok, "err": err})
        if st.button("扫描桶用量（可能较慢）"):
            with st.spinner("扫描中…"):
                usage = scan_bucket_usage(client, bucket, max_objects=20000)
            st.json(usage)

def _format_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    for unit, div in (("KiB", 1024), ("MiB", 1024**2), ("GiB", 1024**3), ("TiB", 1024**4)):
        if n < div * 1024:
            return f"{n / div:.2f} {unit}"
    return f"{n / 1024**4:.2f} PiB"


def _render_copy_link_control(url: str, key_prefix: str) -> None:
    """内嵌小页：一键复制预签名字符串（需浏览器允许剪贴板）。"""
    safe_js = json.dumps(url)
    components.html(
        f"""
        <div style="font-family: system-ui, sans-serif;">
        <button
            id="btn_{key_prefix}"
            style="padding: 0.35rem 0.75rem; cursor: pointer; border-radius: 6px;
                   border: 1px solid #ccc; background: #f7f7f7;"
            onclick="navigator.clipboard.writeText({safe_js}).then(() => {{
                const b = document.getElementById('btn_{key_prefix}');
                b.textContent = '已复制';
                setTimeout(() => {{ b.textContent = '复制直链'; }}, 2000);
            }}).catch(() => alert('复制失败，请手动从下方文本框复制')); return false;"
        >复制直链</button>
        <span style="margin-left: 0.5rem; color: #666; font-size: 0.85rem;">HTTPS 页面内复制更稳定</span>
        </div>
        """,
        height=50,
    )


def render_download_interaction(row: pd.Series) -> None:
    """
    预签名直链：浏览器 / 下载工具直连 RGW，不经 Streamlit 进程中转。

    - 对于 protocol == 's3' 的记录：提供预签名 URL。
    - 对于 protocol == 'cephfs' 的记录：展示挂载路径提示，由运维/训练节点直接访问。
    """
    protocol = (str(row.get("storage_protocol") or "s3")).lower()
    s3_path = str(row.get("s3_path") or "")

    if protocol != "s3":
        st.info("该记录配置的存储协议为 **CephFS**。可通过挂载路径或一键下载获取文件。")
        st.text(f"登记路径 URI: {s3_path or '—'}")

        base = (os.getenv("CEPHFS_DOWNLOAD_BASE_URL") or "").strip()
        if not base:
            guess_port = (os.getenv("CEPHFS_DL_PORT") or "9000").strip() or "9000"
            guess_host = (os.getenv("MIDPLATFORM_HOST") or "127.0.0.1").strip() or "127.0.0.1"
            if guess_host == "0.0.0.0":
                guess_host = "127.0.0.1"
            base = f"http://{guess_host}:{guess_port}"
            os.environ["CEPHFS_DOWNLOAD_BASE_URL"] = base
        base = base.rstrip("/")
        st.caption(f"下载服务：`{base}`")
        if not s3_path.lower().startswith("cephfs://"):
            st.warning("当前记录不是 cephfs:// URI，无法生成下载链接。")
            return

        from urllib.parse import quote

        url = f"{base}/download?uri={quote(s3_path, safe='')}"
        # 兼容不同 Streamlit 版本
        if hasattr(st, "link_button"):
            st.link_button("下载文件（CephFS）", url, type="primary", width="stretch")
        else:
            st.markdown(f"[下载文件（CephFS）]({url})")
            st.caption("若按钮不可用，请点击上方链接开始下载。")
        return

    st.markdown(
        "**下载说明**：点击下方生成后，可用「浏览器打开」或「复制直链」到迅雷/curl；"
        "数据流直接从 **Ceph RGW** 到客户端，不会占满大屏服务器带宽与磁盘。"
    )

    try:
        bkt, obj_key = parse_s3_uri(s3_path)
    except ValueError as e:
        st.warning(f"当前记录的 `s3_path` 无法解析为 `s3://bucket/key`，无法下载：{e}")
        return

    m1, m2, m3 = st.columns(3)
    m1.metric("登记文件名", str(row.get("file_name") or "—"))
    sz = row.get("file_size_bytes")
    if sz is not None and not (isinstance(sz, float) and pd.isna(sz)):
        try:
            m2.metric("登记大小", _format_bytes(int(sz)))
        except (TypeError, ValueError):
            m2.metric("登记大小", "—")
    else:
        m2.metric("登记大小", "—")
    m3.markdown(f"**对象键**  \n`{obj_key}`")

    row_id = int(row.get("id") or 0)
    ttl_presets = {"15 分钟": 900, "1 小时": 3600, "8 小时": 28800, "24 小时": 86400}
    ttl_choice = st.radio(
        "直链有效期（签名覆盖时间）",
        list(ttl_presets.keys()) + ["自定义…"],
        horizontal=True,
        index=1,
        key=f"ttl_choice_{row_id}",
    )
    if ttl_choice == "自定义…":
        default_ttl = int(os.getenv("PRESIGN_EXPIRES_SECONDS", "3600") or "3600")
        ttl_sec = st.slider(
            "秒数",
            min_value=60,
            max_value=86400,
            value=min(max(60, default_ttl), 86400),
            step=60,
            key=f"ttl_sec_{row_id}",
        )
    else:
        ttl_sec = ttl_presets[ttl_choice]

    if st.session_state.get("_download_row_id") != row_id:
        st.session_state["_download_row_id"] = row_id
        st.session_state.pop("_presign_bundle", None)

    col_a, col_b = st.columns(2)
    with col_a:
        do_sign = st.button(
            "生成下载直链",
            type="primary",
            width="stretch",
            key=f"sign_one_{row_id}",
        )
    with col_b:
        st.caption(f"桶 `s3://{bkt}/` · TTL **{ttl_sec}s**")

    if do_sign:
        try:
            client, used_ep = get_rgw_client_resource()
            url = presigned_get_object_url(client, bkt, obj_key, expires_in=ttl_sec)
        except Exception as ex:
            st.error(f"生成预签名 URL 失败：**{ex}**")
        else:
            st.session_state["_presign_bundle"] = {
                "url": url,
                "endpoint": used_ep,
                "ttl_sec": ttl_sec,
                "bucket": bkt,
                "key": obj_key,
            }
            st.success(f"已就绪 · RGW：`{used_ep}` · 约 **{ttl_sec // 60} 分钟**内有效")

    bundle = st.session_state.get("_presign_bundle")
    if bundle:
        url = bundle["url"]
        st.text_input(
            "直链（可全选复制）",
            value=url,
            help="含签名参数，勿发到公网",
            key=f"presign_url_{row_id}",
        )
        row_btns = st.columns([1, 1, 2])
        with row_btns[0]:
            if hasattr(st, "link_button"):
                st.link_button("浏览器打开", url, width="stretch")
            else:
                safe_href = html.escape(url, quote=True)
                st.markdown(
                    f'<a href="{safe_href}" target="_blank" rel="noopener noreferrer">'
                    "浏览器打开（新标签）</a>",
                    unsafe_allow_html=True,
                )
        with row_btns[1]:
            _render_copy_link_control(url, key_prefix=f"cp_{row_id}")

        with st.expander("命令行下载（可选）"):
            st.code(
                f'curl -fL -o "{row.get("file_name") or "download.bin"}" \\\n  "{url}"',
                language="bash",
            )

        with st.expander("安全提示"):
            st.markdown(
                "- 该链接在未过期前等同于临时授权，**不要截图发群**。\n"
                "- 切换上方「所选记录」后，缓存直链会清空以免误下错文件。"
            )


def _cephfs_download_url(uri: str) -> str | None:
    base = (os.getenv("CEPHFS_DOWNLOAD_BASE_URL") or "").strip().rstrip("/")
    if not base:
        return None
    u = (uri or "").strip()
    if not u.lower().startswith("cephfs://"):
        return None
    from urllib.parse import quote

    return f"{base}/download?uri={quote(u, safe='')}"


def render_download_dispatch(rows: pd.DataFrame) -> None:
    st.subheader("📦 下载 / 分发")
    if rows is None or rows.empty:
        st.info("未选择资产。")
        return

    rows = rows.reset_index(drop=True)
    if len(rows) == 1:
        render_download_interaction(rows.iloc[0])
        return

    options = []
    for i, r in rows.iterrows():
        options.append(f"[{i}] {r.get('dataset_name') or '—'} / {r.get('file_name') or '—'}")

    pick_label = st.selectbox("选择要下载的文件", options, index=0)
    try:
        pick_idx = int(pick_label.split("]", 1)[0].lstrip("["))
    except Exception:
        pick_idx = 0
    pick_idx = min(max(0, pick_idx), len(rows) - 1)
    render_download_interaction(rows.iloc[pick_idx])

    protocols = set(rows["storage_protocol"].fillna("s3").astype(str).str.lower().tolist())
    if len(protocols) != 1:
        st.caption("选中列表包含多种存储协议，批量下载清单仅展示路径/URI。")
        st.text_area("批量清单", value="\n".join(rows["s3_path"].fillna("").astype(str).tolist()), height=160)
        return

    proto = next(iter(protocols))
    if proto == "cephfs":
        urls = []
        for uri in rows["s3_path"].fillna("").astype(str).tolist():
            u = _cephfs_download_url(uri)
            if u:
                urls.append(u)
        if not urls:
            st.caption("未能生成 CephFS 下载链接：请检查 `CEPHFS_DOWNLOAD_BASE_URL` 与 `cephfs://` URI。")
            return
        st.text_area("批量下载直链（每行一个）", value="\n".join(urls), height=200)
        return

    if proto == "s3":
        ttl_presets = {"15 分钟": 900, "1 小时": 3600, "8 小时": 28800, "24 小时": 86400}
        ttl_choice = st.radio(
            "批量直链有效期",
            list(ttl_presets.keys()) + ["自定义…"],
            horizontal=True,
            index=1,
            key="bulk_ttl_choice",
        )
        if ttl_choice == "自定义…":
            default_ttl = int(os.getenv("PRESIGN_EXPIRES_SECONDS", "3600") or "3600")
            ttl_sec = st.slider(
                "秒数",
                min_value=60,
                max_value=86400,
                value=min(max(60, default_ttl), 86400),
                step=60,
                key="bulk_ttl_sec",
            )
        else:
            ttl_sec = ttl_presets[ttl_choice]

        max_batch = int(os.getenv("PRESIGN_BULK_MAX", "50") or "50")
        do_sign_all = st.button(f"生成批量直链（最多 {max_batch} 条）", type="primary", width="stretch")
        if not do_sign_all:
            return

        if len(rows) > max_batch:
            st.warning(f"当前选择 {len(rows)} 条，超过上限 {max_batch}；请缩小选择范围后重试。")
            return

        try:
            client, used_ep = get_rgw_client_resource()
        except Exception as ex:
            st.error(f"无法连接 RGW，生成失败：{ex}")
            return

        out_rows = []
        for _, r in rows.iterrows():
            s3_uri = str(r.get("s3_path") or "")
            try:
                bkt, obj_key = parse_s3_uri(s3_uri)
                url = presigned_get_object_url(client, bkt, obj_key, expires_in=ttl_sec)
            except Exception as ex:
                url = f"ERROR: {ex}"
            out_rows.append({"dataset_name": r.get("dataset_name"), "file_name": r.get("file_name"), "url": url})

        st.success(f"已生成批量直链 · RGW：`{used_ep}` · TTL **{ttl_sec}s**")
        st.dataframe(pd.DataFrame(out_rows), width="stretch", hide_index=True)
        st.text_area("批量下载直链（每行一个，含 ERROR 行）", value="\n".join([x["url"] for x in out_rows]), height=240)
        return


def render_ceph_panel():
    st.subheader("Ceph RGW（S3）存储状态")
    st.markdown(
        "标准 **S3 API 没有**「返回桶总占用」的单一接口；"
        "看板通过 **ListObjectsV2** 分页累加 `Size` 得到对象数与字节和。"
        "对象极多时请设置**上限或前缀**；**集群池总容量**需在 Ceph Dashboard、`radosgw-admin` 或 Prometheus 查看。"
    )

    if "ceph_scan" not in st.session_state:
        st.session_state.ceph_scan = None
    if "ceph_endpoint" not in st.session_state:
        st.session_state.ceph_endpoint = None

    try:
        client, endpoint = get_rgw_client_resource()
    except Exception as e:
        st.warning(f"无法连接 Ceph RGW（检查网络与 `CEPH_*` 环境变量）：{e}")
        return

    bucket = os.getenv("CEPH_BUCKET", "robotics-datasets").strip()
    st.caption(f"当前可用 **RGW 端点**：`{endpoint}`　**桶**：`{bucket}`")
    st.session_state.ceph_endpoint = endpoint

    ok, err = head_bucket_status(client, bucket)
    if ok:
        st.success("桶状态：**可访问**（HeadBucket 成功）")
    else:
        st.error(f"桶不可用：**{err}**")
        return

    default_cap = int(os.getenv("CEPH_SCAN_MAX_OBJECTS", "50000") or "50000")
    col_a, col_b = st.columns(2)
    with col_a:
        cap = st.number_input(
            "最多枚举对象数（防卡死；0 = 不限制，大桶慎用）",
            min_value=0,
            value=default_cap,
            step=1000,
        )
    with col_b:
        prefix = st.text_input("对象前缀（可选，如 `DROID_TEST/`）", value="")

    if st.button("扫描桶并汇总占用", type="primary"):
        max_obj = None if cap == 0 else int(cap)
        if cap == 0:
            st.warning("未设置枚举上限，若对象极多可能长时间占用页面请求，请谨慎使用。")

        bar = st.progress(0.0)

        def progress_cb(n: int) -> None:
            if max_obj and max_obj > 0:
                bar.progress(min(1.0, float(n) / float(max_obj)))
            else:
                bar.progress(1.0)

        try:
            with st.spinner("正在列举对象并累加大小…"):
                stats = scan_bucket_usage(
                    client,
                    bucket,
                    prefix=prefix.strip(),
                    max_objects=max_obj,
                    progress_cb=progress_cb,
                )
        except Exception as e:
            bar.empty()
            st.error(f"扫描失败：{e}")
            return

        bar.empty()
        st.session_state.ceph_scan = stats

    scan = st.session_state.ceph_scan
    if scan:
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("对象数（本次）", f"{int(scan['object_count']):,}")
        m2.metric("对象总大小", _format_bytes(int(scan["total_bytes"])))
        m3.metric("原始字节", f"{int(scan['total_bytes']):,}")
        m4.metric("是否未扫完", "是" if scan["truncated"] else "否")
        st.caption(
            f"前缀：**{scan['prefix']}**　"
            f"是否完整列举：**{'是' if scan.get('completed_full_scan') else '否'}**"
        )
        if scan["truncated"]:
            st.info("已达到「最多枚举」上限，结果**小于**桶内真实总量；可提高上限或缩小前缀后重试。")


if __name__ == "__main__":
    main()
