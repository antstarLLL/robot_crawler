"""
Streamlit 轻量看板：Ceph RGW 占用（可选扫描）+ PostgreSQL 元数据。
启动: streamlit run dashboard.py
"""
from __future__ import annotations

import html
import json
import os
import shutil
import sys
import uuid
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlparse

import pandas as pd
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
from robot_crawler.database.cephfs_scanner import reconcile_cephfs_catalog_deleted, scan_cephfs_and_register

# 路径逐级筛选：与表单「数据集」独立，可先用此处限定数据集以缩小候选项
_PATH_SEG_ANY = "(不限)"

# st.file_uploader 单文件上限（MB）；与 Streamlit server.maxUploadSize 等配置配合。
_IMPORT_FILE_UPLOADER_MAX_MB = 2_000_000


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


def _default_import_browser_cwd() -> str:
    """Import Server 路径浏览默认目录：优先环境变量，其次与 import_server 一致的 Robotdata 挂载。"""
    cands: list[str] = []
    for c in (
        (os.getenv("IMPORT_BROWSER_DEFAULT") or "").strip(),
        "/home/ubuntu/cephfs/Robotdata",
        (os.getenv("CEPHFS_ROOT") or "").strip(),
        str(Path.home()),
    ):
        if c and c not in cands:
            cands.append(c)
    for raw in cands:
        p = Path(raw).expanduser()
        if p.is_dir():
            try:
                return str(p.resolve())
            except Exception:
                return str(p)
    return str(Path.home().expanduser())


def _import_http_json(method: str, url: str, payload: dict | None = None) -> tuple[bool, object]:
    try:
        data = None
        headers: dict[str, str] = {}
        if method.upper() == "POST":
            if payload is not None:
                data = json.dumps(payload).encode("utf-8")
                headers["Content-Type"] = "application/json"
            else:
                data = b""
        req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read().decode("utf-8")
            return True, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        try:
            msg = e.read().decode("utf-8", errors="replace")
        except Exception:
            msg = str(e)
        return False, f"HTTP {e.code}: {msg}"
    except Exception as e:
        return False, str(e)


def _import_batch_append_unique(batch_key: str, paths: list[str]) -> None:
    """在 batch_key 对应的多行路径末尾追加（去重），仅用于 text_area 实例化之前的更新。"""
    cur = (st.session_state.get(batch_key) or "").strip()
    lines = [x.strip() for x in cur.splitlines() if x.strip()]
    seen = set(lines)
    for raw in paths:
        p = (raw or "").strip()
        if not p or p in seen:
            continue
        lines.append(p)
        seen.add(p)
    st.session_state[batch_key] = "\n".join(lines) + ("\n" if lines else "")


def _import_staging_dir_for_browser_files() -> Path:
    """
    浏览器本机多文件上传后的落盘根目录，须在 Import Server 的 IMPORT_ALLOWED_ROOTS 内。
    可用环境变量 DASHBOARD_IMPORT_UPLOAD_DIR 覆盖。
    """
    custom = (os.getenv("DASHBOARD_IMPORT_UPLOAD_DIR") or "").strip()
    if custom:
        p = Path(custom).expanduser()
    else:
        p = Path(_default_import_browser_cwd()) / ".dashboard_browser_uploads"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _import_save_uploaded_files_to_staging(uploaded: list) -> list[str]:
    """将 file_uploader 返回的一批文件写入暂存目录，返回绝对路径列表。"""
    if not uploaded:
        return []
    root = _import_staging_dir_for_browser_files()
    sub = root / uuid.uuid4().hex[:12]
    sub.mkdir(parents=True, exist_ok=False)
    saved: list[str] = []
    for i, uf in enumerate(uploaded):
        name = Path(getattr(uf, "name", "") or f"file_{i}").name
        dest = sub / f"{i:03d}_{name}"
        dest.write_bytes(uf.getvalue())
        saved.append(str(dest.resolve()))
    return saved


def _import_connection_refused(err: object) -> bool:
    s = str(err)
    return "Connection refused" in s or "Errno 111" in s


def _import_create_task_unified(
    base: str,
    *,
    dataset_name: str,
    sources: list[str],
    storage_protocol: str,
) -> tuple[bool, object]:
    """优先走 HTTP；连接被拒绝时在本进程内直接创建任务（与 import_server 同源逻辑）。"""
    payload = {
        "dataset_name": dataset_name,
        "sources": sources,
        "storage_protocol": storage_protocol,
    }
    ok, res = _import_http_json("POST", f"{base}/import/tasks", payload)
    if ok and isinstance(res, dict) and res.get("task_id"):
        return True, res
    if _import_connection_refused(res):
        try:
            from robot_crawler.database.import_server import CreateImportTaskRequest, execute_create_import_task

            req = CreateImportTaskRequest(
                dataset_name=dataset_name,
                sources=sources,
                storage_protocol=storage_protocol,
            )
            out = execute_create_import_task(req)
            return True, out
        except Exception as e:
            return False, f"本机创建任务失败: {e}"
    return False, res


def _import_list_tasks_unified(base: str, *, limit: int = 8) -> tuple[bool, object]:
    ok, res = _import_http_json("GET", f"{base}/import/tasks?limit={limit}", None)
    if ok and isinstance(res, list):
        return True, res
    if _import_connection_refused(res):
        try:
            from robot_crawler.database.import_service import get_import_manager

            tasks = get_import_manager().list_tasks(limit=limit)
            return True, tasks
        except Exception as e:
            return False, str(e)
    return False, res


def _import_resume_task_unified(base: str, task_id: str) -> tuple[bool, object]:
    """调用 Import Server 的 resume，或在不可达时在本进程内 start_task（依赖 import_service 断点续跑逻辑）。"""
    tid = (task_id or "").strip()
    if not tid:
        return False, "task_id 为空"
    url = f"{base.rstrip('/')}/import/tasks/{quote(tid, safe='')}/resume"
    ok, res = _import_http_json("POST", url, None)
    if ok and isinstance(res, dict):
        return True, res
    if _import_connection_refused(res):
        try:
            from robot_crawler.database.import_service import get_import_manager

            get_import_manager().start_task(tid)
            return True, {"ok": True, "mode": "in_process"}
        except Exception as e:
            return False, str(e)
    return False, res


def _import_public_base_url() -> str:
    """
    浏览器内嵌 JS 访问的 Import Server 根地址。
    远程访问看板时请设置 IMPORT_SERVER_PUBLIC_URL（例如 http://<服务器IP>:9002），勿用仅本机可达的 127.0.0.1。
    """
    return (os.getenv("IMPORT_SERVER_PUBLIC_URL") or os.getenv("IMPORT_SERVER_BASE_URL") or "http://127.0.0.1:9002").rstrip(
        "/"
    )


def _client_visible_host_from_streamlit() -> str | None:
    """从当前浏览器会话的请求头解析地址栏主机名（反代时可从 X-Forwarded-Host 取）。"""
    try:
        if not hasattr(st, "context") or st.context is None:
            return None
        h = st.context.headers
        fwd = (h.get("X-Forwarded-Host") or h.get("x-forwarded-host") or "").strip()
        raw = fwd or (h.get("Host") or h.get("host") or "").strip()
        if not raw:
            return None
        # 可能为 host:port；反代多个时用第一个
        raw = raw.split(",")[0].strip()
        return raw.split(":")[0].strip() or None
    except Exception:
        return None


def _import_browser_api_base_resolved(fallback_public: str) -> str:
    """
    当配置的 API 仍为 127.0.0.1 时，用用户实际访问看板所用的主机名替换（同机多端口场景），
    避免其它电脑浏览器把请求打到本机 127.0.0.1。
    """
    fb = (fallback_public or "").strip().rstrip("/") or "http://127.0.0.1:9002"
    try:
        pu = urlparse(fb)
        port = pu.port or 9002
        scheme = pu.scheme or "http"
        ch = _client_visible_host_from_streamlit()
        if ch and ch not in ("127.0.0.1", "localhost") and pu.hostname in ("127.0.0.1", "localhost", None, ""):
            return f"{scheme}://{ch}:{port}"
    except Exception:
        pass
    return fb


def _import_pull_browser_paths_session(base: str, token: str) -> tuple[bool, object]:
    """从 Import Server 拉取浏览器直传登记的路径（一次性消费）。"""
    t = (token or "").strip()
    if not t:
        return False, "同步令牌为空"
    url = f"{base.rstrip('/')}/import/browser-upload/session/{quote(t, safe='')}"
    ok, res = _import_http_json("GET", url, None)
    if ok and isinstance(res, dict):
        return True, res
    return False, res


def _cephfs_direct_upload_iframe_html(api_base: str, sync_token: str, *, default_dataset: str) -> str:
    """内嵌 iframe：分片 PUT 到 Import Server，不经 Streamlit 进程缓存整文件。"""
    api_js = json.dumps(api_base)
    tok_js = json.dumps(sync_token)
    ds_attr = json.dumps((default_dataset or "").strip() or "local_import")
    return (
        '<div style="font-family:system-ui,sans-serif;font-size:13px;color:#222;">'
        '<div style="margin-bottom:6px;"><label>子目录（相对 Robotdata，可选）</label><br/>'
        '<input id="impdu_sub" type="text" placeholder="my_dataset/run1" style="width:100%;box-sizing:border-box;"/></div>'
        '<div style="margin-bottom:6px;"><label>dataset_name（写入 catalog）</label><br/>'
        '<input id="impdu_ds" type="text" value='
        + ds_attr
        + ' style="width:100%;box-sizing:border-box;"/></div>'
        '<div style="margin-bottom:6px;"><label style="display:flex;align-items:center;gap:8px;cursor:pointer;">'
        '<input id="impdu_folder" type="checkbox"/> 文件夹模式：弹窗一般一次一个目录；可<strong>拖入多个文件夹</strong>或多次「添加」后加入队列</label></div>'
        '<div style="margin-bottom:6px;"><input id="impdu_files" type="file" multiple /></div>'
        '<div id="impdu_folder_btns" style="display:none;flex-direction:column;gap:8px;margin-bottom:6px;">'
        '<div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">'
        '<button id="impdu_pick_folder" type="button" style="padding:5px 12px;cursor:pointer;border-radius:6px;">添加文件夹到队列…</button>'
        '<button id="impdu_clear_queue" type="button" style="padding:5px 12px;cursor:pointer;border-radius:6px;">清空队列</button>'
        '<span id="impdu_qstat" style="font-size:12px;color:#444;"></span></div>'
        '<div id="impdu_drop" style="padding:12px;border:2px dashed #888;border-radius:8px;text-align:center;font-size:12px;color:#444;background:#fafafa;line-height:1.45;">'
        '将<strong>多个文件夹</strong>从资源管理器<strong>拖到此处</strong>，可一次加入队列<br/>'
        '<span style="font-size:11px;color:#666;">系统「选文件夹」弹窗在 Chrome / Edge / Firefox 中通常<strong>一次只能选一个目录</strong>；多目录请用拖放，或多次点「添加文件夹」。</span>'
        "</div></div>"
        '<button id="impdu_go" type="button" style="padding:6px 14px;cursor:pointer;border-radius:6px;">开始直传到 CephFS</button>'
        '<pre id="impdu_log" style="margin-top:10px;max-height:200px;overflow:auto;background:#f4f4f4;padding:8px;font-size:11px;white-space:pre-wrap;"></pre>'
        "<script>(function(){var _raw="
        + api_js
        + ";function _clientFacingHost(){var h=(window.location.hostname||'').trim();"
        "if(h&&h!=='127.0.0.1'&&h!=='localhost')return h;try{var ph=(window.parent.location.hostname||'').trim();"
        "if(ph&&ph!=='127.0.0.1'&&ph!=='localhost')return ph;}catch(e){}return h||'127.0.0.1';}"
        "function _resolveApi(s){try{var u=new URL(s);"
        "if(u.hostname==='127.0.0.1'||u.hostname==='localhost'){u.hostname=_clientFacingHost();}"
        "u.protocol=window.location.protocol;return u.origin;}catch(e){return String(s||'').trim();}}"
        "var API=_resolveApi(_raw);var SYNC_TOKEN="
        + tok_js
        + ";var CHUNK=2097152;"
        "function log(m){var el=document.getElementById('impdu_log');if(!el)return;"
        "var t=new Date().toISOString().slice(11,19)+' '+String(m);el.textContent=(el.textContent?t+'\\n'+el.textContent:t).split('\\n').slice(0,80).join('\\n');}"
        "function _relFileName(file){var w=file.webkitRelativePath||'';if(w&&String(w).trim())return String(w).replace(/\\\\/g,'/');return file.name;}"
        "var _impduQueue=[];var _impduRelSeen={};var _impduBatchSeq=0;var _impduFolderAdds=0;"
        "function _impduRefreshQstat(){var s=document.getElementById('impdu_qstat');if(s){s.textContent='队列：'+_impduQueue.length+' 个文件（'+_impduFolderAdds+' 次添加）';}}"
        "function _impduResetQueueState(){_impduQueue=[];_impduRelSeen={};_impduBatchSeq=0;_impduFolderAdds=0;_impduRefreshQstat();}"
        "function _impduClearQueue(){var n=_impduQueue.length;_impduResetQueueState();if(n)log('已清空文件夹队列（'+n+' 个文件）');}"
        "function _impduReadAllDirEntries(reader){return new Promise(function(resolve,reject){var acc=[];(function read(){"
        "reader.readEntries(function(batch){if(!batch||!batch.length)return resolve(acc);for(var i=0;i<batch.length;i++)acc.push(batch[i]);read();},reject);})();});}"
        "function _impduWalkFileTree(entry,pathPrefix){pathPrefix=pathPrefix||'';return new Promise(function(resolve,reject){"
        "if(entry.isFile){entry.file(function(file){var rel=((pathPrefix?pathPrefix+'/':'')+file.name).replace(/\\\\/g,'/').replace(/^\\/+/,'');resolve([{file:file,rel:rel}]);},reject);return;}"
        "if(!entry.isDirectory){resolve([]);return;}var prefix=(pathPrefix?pathPrefix+'/':'')+entry.name;"
        "var reader=entry.createReader();_impduReadAllDirEntries(reader).then(function(children){"
        "if(!children.length){resolve([]);return;}Promise.all(children.map(function(ch){return _impduWalkFileTree(ch,prefix);})).then(function(groups){"
        "var flat=[];for(var g=0;g<groups.length;g++)flat=flat.concat(groups[g]);resolve(flat);}).catch(reject);}).catch(reject);});}"
        "function _impduEnqueuePairs(pairs,srcLabel){if(!pairs||!pairs.length)return;var need=false;"
        "for(var j=0;j<pairs.length;j++){if(_impduRelSeen[pairs[j].rel]){need=true;break;}}"
        "_impduBatchSeq++;var pre=need?('__fb'+_impduBatchSeq+'/'):'';var added=0;"
        "for(var i=0;i<pairs.length;i++){var pr=pairs[i];var raw=String(pr.rel||'').replace(/\\\\/g,'/');var up=pre+raw;if(_impduRelSeen[up])continue;"
        "_impduRelSeen[up]=1;_impduQueue.push({file:pr.file,uploadRel:up});added++;}"
        "if(added){_impduFolderAdds++;_impduRefreshQstat();var hint=need?('；与已有路径冲突，本批已加前缀 '+pre.slice(0,-1)):'';"
        "log('已添加'+(srcLabel||'条目')+'（'+added+' 个文件'+hint+'），队列合计 '+_impduQueue.length+'）');}}"
        "function _impduEnqueueFolderPick(files){var arr=Array.from(files||[]);if(!arr.length)return;"
        "var pairs=arr.map(function(f){return {file:f,rel:_relFileName(f)};});_impduEnqueuePairs(pairs,'选窗文件夹');}"
        "function _impduHandleDrop(dt){try{var items=dt&&dt.items;if(!items||!items.length){log('拖放为空');return;}"
        "Promise.all(Array.from(items).map(function(it){var ent=it.webkitGetAsEntry&&it.webkitGetAsEntry();if(!ent)return Promise.resolve([]);return _impduWalkFileTree(ent,'');}))"
        ".then(function(groups){var pairs=[];for(var g=0;g<groups.length;g++)pairs=pairs.concat(groups[g]);"
        "if(!pairs.length){log('未解析到文件（请拖入文件夹或文件）');return;}_impduEnqueuePairs(pairs,'拖放');}).catch(function(err){log('拖放解析失败: '+(err&&err.message||String(err)));});}catch(e){log('拖放错误: '+e);}}"
        "function _impduBindDrop(){var z=document.getElementById('impdu_drop');if(!z||z._impduBound)return;z._impduBound=1;"
        "function hi(on){z.style.background=on?'#eef6ff':'#fafafa';z.style.borderColor=on?'#37a':'#888';}"
        "z.addEventListener('dragenter',function(e){e.preventDefault();e.stopPropagation();hi(true);});"
        "z.addEventListener('dragover',function(e){e.preventDefault();e.stopPropagation();e.dataTransfer.dropEffect='copy';hi(true);});"
        "z.addEventListener('dragleave',function(e){e.preventDefault();e.stopPropagation();if(e.target===z)hi(false);});"
        "z.addEventListener('drop',function(e){e.preventDefault();e.stopPropagation();hi(false);if(!_fd||!_fd.checked){log('请先勾选文件夹模式');return;}_impduHandleDrop(e.dataTransfer);});}"
        "async function uploadOne(file,uploadRelOpt){var ds=(document.getElementById('impdu_ds').value||'').trim()||'local_import';"
        "var sub=(document.getElementById('impdu_sub').value||'').trim();var rel=uploadRelOpt||_relFileName(file);"
        "var initBody=JSON.stringify({filename:rel,total_size:file.size,dataset_name:ds,subdir:sub});"
        "var r=await fetch(API+'/upload/cephfs/init',{method:'POST',headers:{'Content-Type':'application/json'},body:initBody});"
        "if(!r.ok)throw new Error(await r.text());var j=await r.json();var uid=j.upload_id;var off=j.received_bytes||0;"
        "while(off<file.size){var end=Math.min(off+CHUNK,file.size);var slice=file.slice(off,end);var buf=await slice.arrayBuffer();"
        "var pr=await fetch(API+'/upload/cephfs/'+encodeURIComponent(uid)+'/chunk?offset='+off,{method:'PUT',body:buf});"
        "if(!pr.ok)throw new Error(await pr.text());var pj=await pr.json();off=pj.received_bytes;}"
        "var cr=await fetch(API+'/upload/cephfs/'+encodeURIComponent(uid)+'/complete',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});"
        "if(!cr.ok)throw new Error(await cr.text());var cj=await cr.json();return cj.final_path;}"
        "document.getElementById('impdu_go').onclick=async function(){var fi=document.getElementById('impdu_files');var fd=document.getElementById('impdu_folder');"
        "var useQ=fd&&fd.checked&&_impduQueue.length;"
        "if(!useQ&&(!fi||!fi.files||!fi.files.length)){log(fd&&fd.checked?'文件夹队列为空：请点「添加文件夹到队列」或取消勾选改用多文件':'请先选择文件');return;}"
        "var btn=document.getElementById('impdu_go');btn.disabled=true;"
        "try{log('API 基址: '+API);var paths=[];"
        "if(useQ){for(var qi=0;qi<_impduQueue.length;qi++){var it=_impduQueue[qi];var f=it.file;var disp=it.uploadRel;log('上传: '+disp+' ('+f.size+' B)');"
        "var fp=await uploadOne(f,it.uploadRel);paths.push(fp);log('完成: '+fp);}_impduResetQueueState();log('直传完成，已清空文件夹队列');}"
        "else{for(var i=0;i<fi.files.length;i++){var f=fi.files[i];var disp=_relFileName(f);log('上传: '+disp+' ('+f.size+' B)');"
        "var fp=await uploadOne(f);paths.push(fp);log('完成: '+fp);}}"
        "var reg=await fetch(API+'/import/browser-upload/register',{method:'POST',headers:{'Content-Type':'application/json'},"
        "body:JSON.stringify({token:SYNC_TOKEN,paths:paths})});if(!reg.ok)throw new Error(await reg.text());"
        "log('已登记 '+paths.length+' 条路径 → 请在看板点「合并直传路径到待导入列表」');}catch(e){"
        "var m=(e&&e.message)?e.message:String(e);log('错误: '+m+' | 实际请求 API='+API+'（若从其它电脑打开看板，勿用 127.0.0.1；需 Import 监听 0.0.0.0 同端口）');}finally{btn.disabled=false;}};"
        "var _fi=document.getElementById('impdu_files');var _fd=document.getElementById('impdu_folder');var _fb=document.getElementById('impdu_folder_btns');"
        "var _pickBtn=document.getElementById('impdu_pick_folder');var _clrBtn=document.getElementById('impdu_clear_queue');"
        "function _impduSyncFolderUi(silent){if(!_fd||!_fi||!_fb)return;if(_fd.checked){_fi.setAttribute('webkitdirectory','');_fi.setAttribute('directory','');"
        "_fi.style.position='absolute';_fi.style.width='0';_fi.style.height='0';_fi.style.opacity='0';_fi.style.pointerEvents='none';"
        "_fb.style.display='flex';_fb.style.flexDirection='column';_impduRefreshQstat();if(!silent)log('文件夹模式：弹窗通常一次只能选一个目录；可多文件夹拖入下方区域，或多次「添加文件夹」');}"
        "else{_fi.removeAttribute('webkitdirectory');_fi.removeAttribute('directory');_fi.style.cssText='';_fb.style.display='none';"
        "if(_impduQueue.length)_impduClearQueue();else _impduResetQueueState();_fi.value='';if(!silent)log('已切换为文件多选（单次选择）');}}"
        "if(_fd&&_fi){_fd.onchange=function(){_impduSyncFolderUi(false);};"
        "_fi.onchange=function(){if(_fd&&_fd.checked&&_fi.files&&_fi.files.length){_impduEnqueueFolderPick(_fi.files);_fi.value='';}};"
        "if(_pickBtn&&_fi){_pickBtn.onclick=function(){_fi.click();};}"
        "if(_clrBtn){_clrBtn.onclick=function(){_impduClearQueue();};}"
        "_impduBindDrop();_impduSyncFolderUi(true);}"
        "})();</script></div>"
    )


def _import_list_path_local(cwd: str) -> tuple[bool, object]:
    """Import Server 不可用时，在看板进程内直接列目录（与 import_server 相同允许根）。"""
    try:
        from robot_crawler.database.import_server import _is_under_allowed
    except Exception as e:
        return False, str(e)
    raw = (cwd or "").strip()
    if not raw:
        return False, "empty path"
    p = Path(raw).expanduser()
    try:
        rp = p.resolve()
    except Exception:
        rp = p
    if not _is_under_allowed(rp):
        return False, f"path not allowed: {rp}"
    if not rp.exists() or not rp.is_dir():
        return False, "not a directory"
    items: list[dict] = []
    try:
        for child in sorted(rp.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            try:
                st_ = child.stat()
                size, mtime = int(st_.st_size), int(st_.st_mtime)
            except Exception:
                size, mtime = 0, 0
            items.append(
                {"name": child.name, "path": str(child), "is_dir": child.is_dir(), "size": size, "mtime": mtime}
            )
    except Exception as e:
        return False, str(e)
    return True, {"path": str(rp), "items": items}


def _import_list_path_unified(base: str, cwd: str) -> tuple[bool, object, str]:
    """返回 (ok, payload_or_err, source)，source 为 http / local / fail。"""
    list_url = f"{base}/import/paths/list?path={quote(cwd, safe='')}"
    ok, data = _import_http_json("GET", list_url, None)
    if ok and isinstance(data, dict):
        return True, data, "http"
    if _import_connection_refused(data):
        ok2, data2 = _import_list_path_local(cwd)
        return (True, data2, "local") if ok2 else (False, data2, "fail")
    return False, data, "fail"


def _import_mkdir_local(parent: str, name: str) -> tuple[bool, object]:
    try:
        from robot_crawler.database.import_server import _is_under_allowed
    except Exception as e:
        return False, str(e)
    raw_parent = (parent or "").strip()
    name = (name or "").strip()
    if not raw_parent or not name or name in (".", "..") or "/" in name or "\\" in name:
        return False, "invalid parent or name"
    p = Path(raw_parent).expanduser()
    try:
        rp = p.resolve()
    except Exception:
        rp = p
    if not _is_under_allowed(rp) or not rp.is_dir() or not os.access(str(rp), os.W_OK):
        return False, "parent not allowed or not writable"
    child = (rp / name).resolve()
    try:
        child.relative_to(rp)
    except ValueError:
        return False, "path traversal blocked"
    if not _is_under_allowed(child):
        return False, "target not allowed"
    if child.exists():
        if not child.is_dir():
            return False, "exists but not a directory"
        return True, {"ok": True, "path": str(child), "created": False}
    child.mkdir(parents=False, exist_ok=False)
    return True, {"ok": True, "path": str(child), "created": True}


def _import_mkdir_unified(base: str, parent: str, name: str) -> tuple[bool, object]:
    ok, data = _import_http_json("POST", f"{base}/import/paths/mkdir", {"parent": parent, "name": name})
    if ok and isinstance(data, dict) and data.get("ok"):
        return True, data
    if _import_connection_refused(data):
        return _import_mkdir_local(parent, name)
    return False, data


def _import_path_browser_ui(
    base: str,
    *,
    key_prefix: str,
) -> None:
    """路径浏览：上级 / 子目录 / 新建文件夹。"""
    cwd = st.session_state.import_server_cwd
    st.caption("当前")
    st.text(cwd)

    ok_list, listed, src = _import_list_path_unified(base, cwd)
    dir_names: list[str] = []
    if ok_list and isinstance(listed, dict):
        for it in listed.get("items") or []:
            if not isinstance(it, dict) or not (it.get("name") or "").strip():
                continue
            if it.get("is_dir"):
                dir_names.append(str(it["name"]))
        dir_names.sort(key=str.lower)
        if src == "local":
            st.caption(
                "Import Server 未连接：目录浏览走本机；创建任务时看板会直连同一套导入逻辑（与启动服务等价），无需 HTTP。"
            )
    else:
        st.warning(f"无法列出目录：{listed}")

    try:
        cwd_resolved = Path(cwd).expanduser().resolve()
    except Exception:
        cwd_resolved = Path(cwd).expanduser()
    parent_path = str(cwd_resolved.parent)
    at_root = str(cwd_resolved) == parent_path

    # 两行共用同一列宽，保证左中右对齐
    _g0, _g1, _g2 = 1, 5, 1
    nav = st.columns([_g0, _g1, _g2])
    with nav[0]:
        st.caption(" ")
        if st.button("↑上级", disabled=at_root, use_container_width=True, key=f"{key_prefix}nav_up"):
            st.session_state.import_server_cwd = parent_path
            st.rerun()
    with nav[1]:
        st.caption("子目录")
        pick = st.selectbox(
            "子目录选项",
            [""] + dir_names,
            key=f"{key_prefix}subdir",
            label_visibility="collapsed",
        )
    with nav[2]:
        st.caption(" ")
        if st.button("进入", use_container_width=True, key=f"{key_prefix}nav_enter") and pick:
            st.session_state.import_server_cwd = str(Path(cwd) / pick)
            st.rerun()

    mkdir_name_key = f"{key_prefix}mkdir_name"
    clear_flag = f"{key_prefix}mkdir_clear"
    if st.session_state.pop(clear_flag, False):
        st.session_state[mkdir_name_key] = ""
    mk = st.columns([_g0, _g1, _g2])
    with mk[0]:
        st.caption(" ")
        st.write("")
    with mk[1]:
        st.caption("新文件夹名")
        st.text_input(
            "新文件夹名输入",
            key=mkdir_name_key,
            placeholder="单级名称，不含 /",
            label_visibility="collapsed",
        )
    with mk[2]:
        st.caption(" ")
        if st.button("创建", type="secondary", use_container_width=True, key=f"{key_prefix}mkdir_btn"):
            name = (st.session_state.get(mkdir_name_key) or "").strip()
            if not name:
                st.error("请填写文件夹名。")
            else:
                ok_m, res_m = _import_mkdir_unified(base, cwd, name)
                if ok_m and isinstance(res_m, dict) and res_m.get("ok"):
                    st.session_state.import_server_cwd = str(res_m.get("path") or cwd)
                    st.session_state[clear_flag] = True
                    st.rerun()
                else:
                    st.error(str(res_m))


def _import_path_dialog_impl() -> None:
    """应用内弹窗内容：不依赖系统文件管理器（浏览器无法选服务器路径）。"""
    base = (os.getenv("IMPORT_SERVER_BASE_URL") or "http://127.0.0.1:9002").rstrip("/")
    _import_path_browser_ui(base, key_prefix="dlg_")
    if st.button("将当前路径加入待导入列表", use_container_width=True, key="dlg_append_cwd"):
        c = (st.session_state.get("import_server_cwd") or "").strip()
        if not c:
            st.warning("当前路径为空。")
        else:
            _import_batch_append_unique("import_server_batch_sources", [c])
            st.success("已追加；关闭弹窗后可在「待导入」文本框中继续编辑，再点「创建任务」。")
    if st.button("完成", use_container_width=True, key="dlg_done"):
        st.rerun()


_show_import_path_dialog = (
    st.dialog("选择数据路径")(_import_path_dialog_impl) if hasattr(st, "dialog") else None
)


def _render_import_server_local_tab() -> None:
    """本地路径导入：服务器路径浏览 + 本机多文件上传（批量）+ 创建任务。"""
    batch_key = "import_server_batch_sources"
    if batch_key not in st.session_state:
        st.session_state[batch_key] = ""

    if "import_direct_sync_token" not in st.session_state:
        st.session_state.import_direct_sync_token = uuid.uuid4().hex
    if "import_server_dataset_name" not in st.session_state:
        st.session_state.import_server_dataset_name = "local_import"

    base = (os.getenv("IMPORT_SERVER_BASE_URL") or "http://127.0.0.1:9002").rstrip("/")
    public = _import_public_base_url()
    browser_api = _import_browser_api_base_resolved(public)

    if "import_server_cwd" not in st.session_state:
        st.session_state.import_server_cwd = _default_import_browser_cwd()
    cwd = st.session_state.import_server_cwd

    st.markdown("##### 保存/导入路径（服务器侧）")
    st.text(cwd)
    _path_row = st.columns([1, 1])
    with _path_row[0]:
        if _show_import_path_dialog is not None:
            if st.button("选择路径…", key="import_open_path_dialog"):
                _show_import_path_dialog()
        else:
            st.caption("Streamlit 版本过低：目录浏览在下方展开。")
    with _path_row[1]:
        if st.button("将当前路径加入待导入列表", key="import_append_cwd_btn"):
            c = (st.session_state.get("import_server_cwd") or "").strip()
            if not c:
                st.warning("当前路径为空。")
            else:
                _import_batch_append_unique(batch_key, [c])
                st.rerun()
    if _show_import_path_dialog is None:
        _import_path_browser_ui(base, key_prefix="")

    st.markdown("##### 浏览器直传 CephFS（推荐）")
    st.caption(
        "文件由浏览器 **分片 PUT** 到 Import Server，**直接写入**挂载目录 `Robotdata`，不经过 Streamlit 整文件缓存。"
        "内嵌区可 **多选文件**；**文件夹模式**下系统选窗通常一次只能选一个目录，**一次拖入多个文件夹**请用下方虚线区，或多次「添加文件夹」后再「开始直传」。"
        f"内嵌页使用的 API 根：**`{browser_api}`**（若配置仍为 `127.0.0.1`，已按你访问看板时的 **Host / X-Forwarded-Host** 自动换成同主机 `:9002`；"
        "经 **SSH 只转发 localhost** 时无法推断，请设置 **`IMPORT_SERVER_PUBLIC_URL=http://<服务器局域网IP>:9002`**）。"
        "直传完成后点 **「合并直传路径到待导入列表」**，再与下方路径一起 **「创建任务」**（若仅需登记 catalog，直传完成时已尝试 `register_only`，仍可按需建导入任务）。"
    )
    components.html(
        _cephfs_direct_upload_iframe_html(
            browser_api,
            str(st.session_state.import_direct_sync_token),
            default_dataset=str(st.session_state.get("import_server_dataset_name") or "local_import"),
        ),
        height=640,
        scrolling=True,
    )
    if st.button("合并直传路径到待导入列表", key="import_merge_direct_upload_paths", use_container_width=True):
        tok = str(st.session_state.get("import_direct_sync_token") or "")
        with st.spinner("正在拉取直传登记…"):
            ok_m, res_m = _import_pull_browser_paths_session(base, tok)
        if ok_m and isinstance(res_m, dict):
            paths = res_m.get("paths") or []
            clean = [str(p).strip() for p in paths if str(p).strip()]
            if clean:
                _import_batch_append_unique(batch_key, clean)
                st.session_state.import_direct_sync_token = uuid.uuid4().hex
                st.success(f"已合并 {len(clean)} 条路径；已换新同步令牌，可继续直传下一批。")
                st.rerun()
            else:
                st.warning("本次拉取路径列表为空：请先在上方完成直传，或同步令牌已失效（请刷新页面后重试）。")
        else:
            st.error(str(res_m))

    with st.expander("备选：经看板 Streamlit 上传（整文件进入看板进程）", expanded=False):
        st.caption(
            "可多选文件；**批量整目录**请用上方「浏览器直传」勾选 **文件夹模式**，多次 **添加文件夹到队列** 后一次直传（Streamlit 本区无法选文件夹）。"
            "选中后 Streamlit 会把文件传到**看板所在服务器**。适合小文件或与直传 API 不可达时。"
            "填好下方 **dataset_name / 协议** 后点「创建任务」，或与文本框路径合并。"
        )
        uploaded = st.file_uploader(
            "本机文件（可多选）",
            accept_multiple_files=True,
            key="import_server_file_uploader",
            label_visibility="visible",
            max_upload_size=_IMPORT_FILE_UPLOADER_MAX_MB,
        )
        if st.button("将已选文件写入暂存并加入下方列表（可选）", key="import_batch_save_uploads_btn", use_container_width=True):
            saved = _import_save_uploaded_files_to_staging(list(uploaded or []))
            if not saved:
                st.warning("请先在本区选择至少一个文件。")
            else:
                _import_batch_append_unique(batch_key, saved)
                st.rerun()

    st.markdown("##### 导入任务")
    st.caption(
        "**方式一（推荐）**：使用上方「浏览器直传 CephFS」，合并路径后点「创建任务」（或与路径框混用）。"
        "**方式二**：展开「备选：经看板 Streamlit 上传」多选文件后创建任务。"
        "**方式三**：文本框填写服务器绝对路径，或「将当前路径加入待导入列表」。"
    )
    st.caption(
        "**断点续传**：直传按分片追加，中断后可重新「开始直传」（服务端 `.part` 与 meta 支持续写）。"
        "导入任务写 **S3** 时分片进度在库内；写 **CephFS** 时用 `.partial` 续拷；失败或中断后可在「最近任务」点 **恢复任务**。"
    )

    st.text_area(
        "待导入：每行一条绝对路径（可与直传 / Streamlit 上传合并）",
        key=batch_key,
        height=140,
        placeholder="/home/ubuntu/cephfs/Robotdata/my_dataset/episode_0.h5",
    )

    st.markdown("###### dataset_name / 协议 / 创建任务")
    _tr0, _tr1, _tr2 = 2, 1, 1
    th = st.columns([_tr0, _tr1, _tr2])
    with th[0]:
        st.caption("dataset_name")
    with th[1]:
        st.caption("协议")
    with th[2]:
        st.caption("操作")
    tw = st.columns([_tr0, _tr1, _tr2], vertical_alignment="center")
    with tw[0]:
        st.text_input(
            "dataset_name_field",
            key="import_server_dataset_name",
            label_visibility="collapsed",
            placeholder="local_import",
        )
    with tw[1]:
        proto = st.selectbox(
            "协议_field",
            ["auto", "cephfs", "s3"],
            key="import_server_proto",
            label_visibility="collapsed",
        )
    with tw[2]:
        run = st.button("创建任务", type="primary", use_container_width=True)

    if run:
        from_uploads = _import_save_uploaded_files_to_staging(list(uploaded or []))
        raw_lines = (st.session_state.get(batch_key) or "").splitlines()
        from_text = [x.strip() for x in raw_lines if x.strip()]
        seen: set[str] = set()
        sources: list[str] = []
        for p in from_text + from_uploads:
            if p and p not in seen:
                seen.add(p)
                sources.append(p)
        if not sources:
            st.error(
                "待导入为空：请使用 **合并直传路径** / 展开备选 **Streamlit 上传** / 文本框路径 / "
                "「将当前路径加入待导入列表」至少一种方式提供路径。"
            )
        else:
            dsn = (st.session_state.get("import_server_dataset_name") or "local_import").strip() or "local_import"
            ok_t, res_t = _import_create_task_unified(
                base, dataset_name=dsn, sources=sources, storage_protocol=proto
            )
            if ok_t and isinstance(res_t, dict) and res_t.get("task_id"):
                st.success(f"已启动任务 `{res_t['task_id']}`")
                with st.expander("接口返回", expanded=False):
                    st.json(res_t)
            else:
                st.error(str(res_t))

    st.markdown("##### 登记与磁盘对账")
    st.caption(
        "不在后台常驻监听；请在数据变更后点此按钮触发对账（等价于一次「刷新」）。"
        "仅处理固定根路径下、协议为 cephfs 的登记；磁盘仍存在的行不会改动。"
    )
    rec_root = (os.getenv("DASHBOARD_RECONCILE_ROOT") or "").strip() or _default_import_browser_cwd()
    st.text(rec_root)
    if st.button("刷新对账：删除磁盘已不存在的登记", key="import_reconcile_catalog_btn"):
        with st.spinner("正在对账…"):
            try:
                rstats = reconcile_cephfs_catalog_deleted(cephfs_root=rec_root)
                st.success(
                    f"完成：检查 {rstats.examined} 条，删除 {rstats.deleted} 条；"
                    f"跳过(路径不在根下或 URI 异常) {rstats.skipped_outside_root + rstats.skipped_noncephfs_uri}，错误 {rstats.errors}"
                )
            except Exception as e:
                st.error(str(e))

    with st.expander("最近任务", expanded=False):
        ok_lt, tasks = _import_list_tasks_unified(base, limit=8)
        if ok_lt and isinstance(tasks, list) and tasks:
            st.dataframe(pd.DataFrame(tasks), use_container_width=True, hide_index=True)
            resumable = [t for t in tasks if (t.get("status") or "") not in ("COMPLETED", "CANCELED")]
            if resumable:
                labels: dict[str, str] = {}
                for t in resumable:
                    tid = str(t.get("task_id") or "")
                    if not tid:
                        continue
                    stt = str(t.get("status") or "")
                    labels[f"{tid}  ·  {stt}"] = tid
                pick_lbl = st.selectbox("恢复（续跑）任务", list(labels.keys()), key="import_resume_task_pick")
                if st.button("恢复所选任务", key="import_resume_task_btn"):
                    tid = labels[pick_lbl]
                    with st.spinner("正在触发恢复…"):
                        ok_r, res_r = _import_resume_task_unified(base, tid)
                    if ok_r:
                        st.success(f"已触发恢复：`{tid}`")
                        if isinstance(res_r, dict) and res_r.get("mode") == "in_process":
                            st.caption("（本进程直连 ImportManager，未走 HTTP）")
                    else:
                        st.error(str(res_r))
            else:
                st.caption("当前列表中的任务均为已完成或已取消，无需恢复。")
        elif ok_lt:
            st.caption("暂无任务")
        else:
            st.caption(str(tasks))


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


def _format_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    for unit, div in (("KiB", 1024), ("MiB", 1024**2), ("GiB", 1024**3), ("TiB", 1024**4)):
        if n < div * 1024:
            return f"{n / div:.2f} {unit}"
    return f"{n / 1024**4:.2f} PiB"


def _cephfs_mount_disk_usage(path: str) -> tuple[int, int, int] | None:
    """对本机挂载点做 statvfs 口径统计；返回 (total, used, free) 字节。"""
    raw = (path or "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    try:
        rp = p.resolve()
    except Exception:
        rp = p
    if not rp.exists() or not rp.is_dir():
        return None
    try:
        du = shutil.disk_usage(str(rp))
        return (int(du.total), int(du.used), int(du.free))
    except OSError:
        return None


def _render_cephfs_mount_capacity_section() -> None:
    """展示 CephFS（或其它本地挂载）总容量与剩余；非 Ceph MON 整池口径。"""
    st.subheader("CephFS 挂载容量")
    ceph_root = (os.getenv("CEPHFS_ROOT") or "").strip()
    if not ceph_root:
        ceph_root = str(Path(_default_import_browser_cwd()))
    st.caption(
        f"挂载路径：`{ceph_root}` · 使用本机 **`shutil.disk_usage`**（客户端对该挂载点可见空间）。"
        "若存在子目录配额或与集群策略不一致，可能与 `ceph df` 整池统计不同；可通过环境变量 **`CEPHFS_ROOT`** 指定路径。"
    )
    usage = _cephfs_mount_disk_usage(ceph_root)
    if usage is None:
        st.warning("无法读取该路径的容量（目录不存在或无权限）。")
        return
    total, used, free = usage
    m1, m2, m3 = st.columns(3)
    m1.metric("总容量", _format_bytes(total))
    m2.metric("已用", _format_bytes(used))
    m3.metric("剩余", _format_bytes(free))
    try:
        pct = float(used) / float(total) if total else 0.0
        st.progress(min(1.0, max(0.0, pct)))
        st.caption(f"空间占用率：{pct * 100:.1f}%")
    except Exception:
        pass


def main():
    st.set_page_config(page_title="具身数据中台", page_icon="🤖", layout="wide")
    engine = get_engine()
    rgw = None
    try:
        rgw = get_rgw_client_resource()
    except Exception:
        rgw = None

    with st.sidebar:
        st.title("🤖 具身数据中台")
        st.markdown("---")
        page = st.radio("导航菜单", ["📍 总览仪表盘", "🔍 数据资产检索", "📥 自动化入库", "⚙️ 存储池状态"])
        st.markdown("---")

    if page == "📍 总览仪表盘":
        st.header("📍 总览仪表盘")
        summary = load_summary(engine)
        c1, c2, c3 = st.columns(3)
        c1.metric("资产文件数", int(summary.get("file_count") or 0))
        c2.metric("数据集数量", int(summary.get("dataset_count") or 0))
        total_gb = float(summary.get("total_bytes") or 0) / (1024**3)
        c3.metric("总大小(GB)", f"{total_gb:,.4f}")
        _render_cephfs_mount_capacity_section()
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
            st.vega_lite_chart(pie_df, pie_spec, use_container_width=True)

            ov_display = ov.assign(
                total_size_gb=(ov["total_size_bytes"].fillna(0).astype(float) / (1024**3)).round(6)
            )[["dataset_name", "file_count", "total_size_gb"]]
            st.dataframe(
                ov_display,
                use_container_width=True,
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
            use_container_width=True,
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
            st.subheader("💻 一键接入训练代码")
            st.code(_code_for_selection(picked), language="python")
            st.subheader("选中资产详情")
            st.dataframe(picked[["dataset_name", "file_name", "s3_path", "storage_protocol"]], use_container_width=True, hide_index=True)

    elif page == "📥 自动化入库":
        st.header("📥 自动化入库（同步提取/扫描落库）")
        tab1, tab2, tab3 = st.tabs(
            ["从 CephFS 扫描落库", "从 Hugging Face 导入（占位）", "本地路径导入（Import Server）"]
        )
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
            st.info("HF 导入会调用项目内的 ingestion 逻辑（后续在统一 DB 层实现）。当前建议仍通过 Gradio/CLI 步骤 1 信息增强 + 入队下载。")
        with tab3:
            _render_import_server_local_tab()

    elif page == "⚙️ 存储池状态":
        st.header("⚙️ 存储池状态（RGW / Bucket）")
        _render_cephfs_mount_capacity_section()
        st.markdown("---")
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
            st.caption("未配置下载服务：请设置环境变量 `CEPHFS_DOWNLOAD_BASE_URL`，例如 `http://<host>:9000`。")
            return
        base = base.rstrip("/")
        if not s3_path.lower().startswith("cephfs://"):
            st.warning("当前记录不是 cephfs:// URI，无法生成下载链接。")
            return

        from urllib.parse import quote

        url = f"{base}/download?uri={quote(s3_path, safe='')}"
        # 兼容不同 Streamlit 版本
        if hasattr(st, "link_button"):
            st.link_button("下载文件（CephFS）", url, type="primary", use_container_width=True)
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

    ttl_presets = {"15 分钟": 900, "1 小时": 3600, "8 小时": 28800, "24 小时": 86400}
    ttl_choice = st.radio(
        "直链有效期（签名覆盖时间）",
        list(ttl_presets.keys()) + ["自定义…"],
        horizontal=True,
        index=1,
    )
    if ttl_choice == "自定义…":
        default_ttl = int(os.getenv("PRESIGN_EXPIRES_SECONDS", "3600") or "3600")
        ttl_sec = st.slider(
            "秒数",
            min_value=60,
            max_value=86400,
            value=min(max(60, default_ttl), 86400),
            step=60,
        )
    else:
        ttl_sec = ttl_presets[ttl_choice]

    row_id = int(row["id"])
    if st.session_state.get("_download_row_id") != row_id:
        st.session_state["_download_row_id"] = row_id
        st.session_state.pop("_presign_bundle", None)

    col_a, col_b = st.columns(2)
    with col_a:
        do_sign = st.button("生成下载直链", type="primary", use_container_width=True)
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
        st.text_input("直链（可全选复制）", value=url, help="含签名参数，勿发到公网")
        row_btns = st.columns([1, 1, 2])
        with row_btns[0]:
            if hasattr(st, "link_button"):
                st.link_button("浏览器打开", url, use_container_width=True)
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
