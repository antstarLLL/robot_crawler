import argparse
import asyncio
import os
import sys
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Any

from loguru import logger

# Make `robot_crawler` importable even when running `python main.py`.
_HERE = Path(__file__).resolve().parent
_PARENT = _HERE.parent
if str(_PARENT) not in sys.path:
    sys.path.insert(0, str(_PARENT))

from robot_crawler.crawlers.navigation import CrawlResult, NavigationLogic
from robot_crawler.crawlers.discovery import discover_dataset_page
from robot_crawler.crawlers.sites import TARGET_START_URLS
from robot_crawler.discovery.hf_parser import expand_hf_org_url_to_dataset_urls
from robot_crawler.core.config import load_config
from robot_crawler.core.factory import CrawlerFactory
from robot_crawler.core.output import write_outputs
from robot_crawler.utils.url_utils import is_non_web_navigation_uri
from robot_crawler.auth.token_manager import TokenManager
from robot_crawler.core.catalog_io import (
    write_catalog,
    load_catalog_jsonl,
    filter_catalog_for_deep,
    selection_from_file,
)
from robot_crawler.db.engine import get_pg_context
from robot_crawler.db.migrations import ensure_schema
from robot_crawler.db.tasks import enqueue_from_catalog_rows, retry_failed_tasks, tasks_to_report_rows
from robot_crawler.core.download_runner import DownloadRunner, DownloadRunnerConfig
from robot_crawler.core.download_report import write_download_report
from robot_crawler.auth.state import AuthState
from robot_crawler.utils.logging import setup_logging
from robot_crawler.utils.url_utils import is_probably_http_url, normalize_url


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Robot Dataset Downloader：默认 API 目录/下载；深度爬取需 --playwright。"
    )
    parser.add_argument(
        "--phase",
        choices=["deep", "discover", "both"],
        default="deep",
        help="discover=仅抓元数据+README目录; deep=深度爬取链接; both=先目录后深度(同一次运行需配合选择参数).",
    )
    parser.add_argument("--discover-expand", type=int, default=0, help="目录阶段额外抓取同源相关页数量(0关闭).")
    parser.add_argument(
        "--from-catalog",
        type=str,
        default=None,
        help="深度阶段：从该 JSONL 目录文件读取条目(由 discover 生成).",
    )
    parser.add_argument(
        "--deep-all",
        action="store_true",
        help="深度阶段：对目录中全部 source_url 执行深度爬取.",
    )
    parser.add_argument(
        "--deep-marked-only",
        action="store_true",
        help="深度阶段：仅爬取目录里 selected_for_deep=true 的条目(可在 CSV 中手工勾选).",
    )
    parser.add_argument("--select-file", type=str, default=None, help="深度阶段：每行一条要选中的 source_url.")
    parser.add_argument(
        "--select-entry-ids",
        type=str,
        default=None,
        help="深度阶段：逗号分隔的 entry_id.",
    )
    parser.add_argument("--config", type=str, default=None, help="YAML config file path.")
    parser.add_argument(
        "--targets",
        nargs="+",
        default=["all"],
        help="Built-in targets: bones openx droid rh20t fourier ario, or all/none.",
    )
    parser.add_argument("--file", type=str, default=None, help="Input file with one URL per line.")
    parser.add_argument("--url", type=str, action="append", default=None, help="One extra URL (repeatable).")
    parser.add_argument("--out-dir", type=str, default=None, help="Output directory.")
    parser.add_argument("--out-prefix", type=str, default="crawl_result", help="Output file prefix.")
    parser.add_argument("--max-depth", type=int, default=3, help="Max deep recursion depth.")
    parser.add_argument("--concurrency", type=int, default=3, help="Max parallel site tasks.")
    parser.add_argument(
        "--storage-state",
        type=str,
        default=None,
        help="Playwright storage_state json (cookies/localStorage).",
    )
    parser.add_argument("--no-headless", action="store_true", help="Disable headless (visible browser).")
    parser.add_argument("--debug", action="store_true", help="Debug mode (headless=False, verbose logs).")
    parser.add_argument("--navigation-timeout-ms", type=int, default=45000, help="Navigation timeout per step.")
    parser.add_argument(
        "--playwright",
        action="store_true",
        help="使用 Chromium/Playwright（深度爬取必须开启；目录阶段可选）",
    )
    parser.add_argument("--enqueue-from-catalog", type=str, default=None, help="将目录 JSONL 入队到 SQLite 下载任务表.")
    parser.add_argument("--run-downloads", action="store_true", help="执行下载任务(pending).")
    parser.add_argument("--retry-failed", action="store_true", help="将 failed 任务重置为 pending 再执行.")
    parser.add_argument("--download-limit", type=int, default=None, help="本次最多执行多少下载任务.")
    parser.add_argument("--download-db-path", type=str, default=None, help="(已弃用) 旧版 SQLite 下载任务库路径；当前使用 PG 作为任务与元数据中心。")
    parser.add_argument("--download-data-dir", type=str, default=None, help="下载文件保存目录.")
    parser.add_argument("--download-concurrency", type=int, default=None, help="下载并发度.")
    parser.add_argument("--max-retries", type=int, default=None, help="下载任务最大重试次数.")
    parser.add_argument("--backoff-seconds", type=int, default=None, help="下载失败重试退避秒数.")
    parser.add_argument("--ceph-enable", action="store_true", help="下载完成后上传到 Ceph 并写入 PostgreSQL 元数据(datasets_catalog).")
    parser.add_argument("--ceph-protocol", type=str, default=None, help="Ceph 存储协议：s3(默认RGW) 或 cephfs(需挂载).")
    parser.add_argument("--ceph-remove-local", action="store_true", help="上传成功后删除本地文件/目录，节省磁盘.")
    parser.add_argument("--cephfs-scan-root", type=str, default=None, help="扫描 CephFS 挂载目录并同步落库（只登记元数据，不下载/不上传）。")
    parser.add_argument("--cephfs-scan-prefix", type=str, default="", help="可选：仅扫描 cephfs-scan-root 下的子目录前缀。")
    parser.add_argument("--cephfs-dataset-name", type=str, default="", help="可选：扫描落库时固定 dataset_name（默认取根目录下第一层目录名）。")
    parser.add_argument("--cephfs-scan-include-cache", action="store_true", help="扫描时包含 .cache/（默认跳过）。")
    parser.add_argument("--hf-token", type=str, action="append", default=None, help="可重复，HF token 列表.")
    parser.add_argument("--github-token", type=str, action="append", default=None, help="可重复，GitHub token 列表.")
    parser.add_argument("--write-download-report", action="store_true", help="导出下载任务报表到 outputs.")
    return parser.parse_args()


def load_urls_from_file(path: str) -> List[str]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Input file not found: {path}")
    urls: List[str] = []
    for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        urls.append(s)
    return urls


def _build_token_manager(cfg: Any, args: argparse.Namespace) -> TokenManager:
    hf = list(cfg.hf_tokens or [])
    gh = list(cfg.github_tokens or [])
    if args.hf_token:
        hf.extend(args.hf_token)
    if args.github_token:
        gh.extend(args.github_token)
    for path, bucket in [(getattr(cfg, "hf_token_file", "") or "", hf), (getattr(cfg, "github_token_file", "") or "", gh)]:
        if not path:
            continue
        p = Path(path).expanduser()
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if s and not s.startswith("#") and s not in bucket:
                bucket.append(s)
    return TokenManager(hf_tokens=hf, github_tokens=gh)


def resolve_targets(target_args: List[str]) -> List[str]:
    normalized = [t.strip().lower() for t in target_args if t.strip()]
    if not normalized or "all" in normalized:
        return list(TARGET_START_URLS.keys())
    if "none" in normalized:
        return []
    out: List[str] = []
    for t in normalized:
        if t in TARGET_START_URLS:
            out.append(t)
    return out


async def crawl_one(
    browser,
    sem: asyncio.Semaphore,
    *,
    crawler_cls,
    start_url: str,
    target_name: str,
    debug: bool,
    max_depth: int,
    navigation_timeout_ms: int,
    storage_state: Optional[str],
) -> CrawlResult:
    if is_non_web_navigation_uri(start_url):
        return CrawlResult(
            target_name=target_name,
            source_url=start_url,
            jump_path=[start_url],
            final_download_url=start_url,
            status="NonWebResource",
            notes=(
                "磁力/ed2k/迅雷链不是网页 URL，浏览器无法导航打开；已原样写入 final_download_url。"
                "文件本体需用 BT/迅雷等客户端下载，本程序不下载种子或视频二进制。"
            ),
        )

    async with sem:
        # Retry on network timeouts / transient failures (best-effort).
        retry_delays_s = [2, 4, 8]
        last_result: Optional[CrawlResult] = None
        for attempt in range(3):
            context = await browser.new_context(storage_state=storage_state) if storage_state else await browser.new_context()
            try:
                crawler = crawler_cls(
                    context,
                    debug=debug,
                    navigation_timeout_ms=navigation_timeout_ms,
                )
                crawler.name = target_name  # ensure consistent label
                logic = NavigationLogic(crawler, max_depth=max_depth)
                result = await logic.trace_download_path(start_url)
                last_result = result

                # Only retry on "Error" that looks timeout-related.
                if result.status == "Error" and attempt < 2:
                    notes_l = (result.notes or "").lower()
                    if "timeout" in notes_l or "timed out" in notes_l or "navigation" in notes_l:
                        await asyncio.sleep(retry_delays_s[attempt])
                        continue
                return result
            except Exception as e:
                last_result = CrawlResult(
                    target_name=target_name,
                    source_url=start_url,
                    jump_path=[start_url],
                    final_download_url=None,
                    status="Error",
                    notes=f"Unhandled exception: {e}",
                )
                if attempt < 2:
                    await asyncio.sleep(retry_delays_s[attempt])
                    continue
                return last_result
            finally:
                try:
                    await context.close()
                except Exception:
                    pass

        # Should never reach here, but keep a fallback.
        return last_result or CrawlResult(
            target_name=target_name,
            source_url=start_url,
            jump_path=[start_url],
            final_download_url=None,
            status="Error",
            notes="Unknown retry failure",
        )


async def discover_batch(
    browser,
    sem: asyncio.Semaphore,
    *,
    start_items: List[Tuple[str, str, str]],
    navigation_timeout_ms: int,
    storage_state: Optional[str],
    discover_expand: int,
) -> List[Any]:
    factory = CrawlerFactory()

    async def one_item(item: Tuple[str, str, str]) -> List[Any]:
        _tag, url, label = item
        async with sem:
            ctx = await browser.new_context(storage_state=storage_state) if storage_state else await browser.new_context()
            out: List[Any] = []
            try:
                target_label = factory.pick(url)[1] if label == "semantic" else label
                entry = await discover_dataset_page(
                    ctx,
                    start_url=url,
                    target_name=target_label,
                    navigation_timeout_ms=navigation_timeout_ms,
                )
                out.append(entry)
                if discover_expand > 0 and entry.related_page_urls:
                    for sub in entry.related_page_urls[:discover_expand]:
                        sub_entry = await discover_dataset_page(
                            ctx,
                            start_url=sub,
                            target_name=f"{target_label}/related",
                            navigation_timeout_ms=navigation_timeout_ms,
                        )
                        out.append(sub_entry)
            finally:
                try:
                    await ctx.close()
                except Exception:
                    pass
            return out

    nested = await asyncio.gather(*[one_item(it) for it in start_items])
    flat: List[Any] = []
    for lst in nested:
        flat.extend(lst)
    return flat


async def main_async() -> None:
    args = parse_args()
    setup_logging(debug=args.debug)
    cfg = load_config(args.config, base_dir=_HERE)

    # --- CephFS 扫描落库（无需 Playwright / 无需下载）---
    if args.cephfs_scan_root:
        from robot_crawler.database.cephfs_scanner import scan_cephfs_and_register

        stats = scan_cephfs_and_register(
            cephfs_root=args.cephfs_scan_root,
            prefix=args.cephfs_scan_prefix or "",
            remove_cache=not bool(args.cephfs_scan_include_cache),
            dataset_name_override=args.cephfs_dataset_name or "",
            extra_meta={"note": "manual cephfs scan"},
            pg_user=getattr(cfg, "pg_user", "") or None,
            pg_password=getattr(cfg, "pg_password", "") or None,
            pg_host=getattr(cfg, "pg_host", "") or None,
            pg_port=getattr(cfg, "pg_port", "") or None,
            pg_db=getattr(cfg, "pg_db", "") or None,
        )
        logger.info("CephFS scan stats: {}", stats)
        print(f"CEPHFS_SCAN_STATS={stats}")
        return

    if args.debug:
        headless = False
    else:
        headless = not bool(args.no_headless)  # default True unless --no-headless

    # If running on a headless server (no X11), Playwright headed mode will fail.
    # Force headless=True regardless of debug/no-headless.
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
        if not headless:
            logger.warning("No DISPLAY detected; forcing headless=True to avoid XServer errors.")
        headless = True

    out_dir = Path(args.out_dir) if args.out_dir else (_HERE / "outputs")
    out_dir.mkdir(parents=True, exist_ok=True)

    # --- 下载任务层（PG 作为唯一事实来源） ---
    data_dir = Path(args.download_data_dir or cfg.download_data_dir)
    if not data_dir.is_absolute():
        data_dir = (_HERE / data_dir).resolve()
    pg = get_pg_context(cfg)
    ensure_schema(pg.engine)
    SessionLocal = pg.SessionLocal

    if args.enqueue_from_catalog:
        rows = load_catalog_jsonl(Path(args.enqueue_from_catalog))
        with SessionLocal() as session:
            n = enqueue_from_catalog_rows(session, rows)
            session.commit()
        logger.info("Enqueued {} tasks from catalog: {}", n, args.enqueue_from_catalog)
        print(f"ENQUEUED={n}")

    if args.retry_failed:
        with SessionLocal() as session:
            n_retry = retry_failed_tasks(session)
        logger.info("Reset {} failed tasks to pending", n_retry)
        print(f"RETRY_RESET={n_retry}")

    if args.run_downloads:
        tok = _build_token_manager(cfg, args)
        runner_cfg = DownloadRunnerConfig(
            concurrency=args.download_concurrency or cfg.download_concurrency,
            max_retries=args.max_retries if args.max_retries is not None else cfg.max_retries,
            backoff_seconds=args.backoff_seconds if args.backoff_seconds is not None else cfg.backoff_seconds,
            network_retry_sleep_seconds=float(cfg.network_retry_sleep_seconds),
            min_free_disk_gb=float(cfg.min_free_disk_gb),
            hf_tokens=tok.all_hf_tokens(),
            github_tokens=tok.all_github_tokens(),
            ceph_enable=bool(args.ceph_enable or getattr(cfg, "ceph_enable", False)),
            ceph_protocol=(args.ceph_protocol or getattr(cfg, "ceph_protocol", "s3") or "s3"),
            ceph_remove_local=bool(args.ceph_remove_local or getattr(cfg, "ceph_remove_local", False)),
            ceph_cfg=cfg,
        )
        runner = DownloadRunner(data_dir=data_dir, config=runner_cfg, pg_cfg=cfg)
        stats = runner.run(include_failed=False, limit=args.download_limit)
        logger.info("Download run stats: {}", stats)
        print(f"DOWNLOAD_STATS={stats}")
        print(f"DOWNLOAD_DATA_DIR={data_dir.resolve()}")

    if args.write_download_report or args.run_downloads or args.enqueue_from_catalog or args.retry_failed:
        with SessionLocal() as session:
            report_rows = tasks_to_report_rows(session)
        report_jsonl, report_csv = write_download_report(report_rows, out_dir)
        logger.info("Download report saved: {} and {}", report_jsonl, report_csv)
        print(f"DOWNLOAD_REPORT_JSONL={report_jsonl}")
        print(f"DOWNLOAD_REPORT_CSV={report_csv}")

    # 无爬取意图时：仅下载管线或仅导出报表则直接结束，不启动 Playwright。
    explicit_crawl_intent = any(
        [
            args.url,
            args.file,
            args.from_catalog,
            args.deep_all,
            args.deep_marked_only,
            args.select_file,
            args.select_entry_ids,
            args.discover_expand > 0,
            args.targets != ["all"],
        ]
    )
    download_only_requested = args.run_downloads or args.enqueue_from_catalog or args.retry_failed
    write_report_only = args.write_download_report and not download_only_requested
    if not explicit_crawl_intent:
        if download_only_requested:
            return
        if write_report_only:
            return

    builtin_targets = resolve_targets(args.targets)
    custom_urls: List[str] = []
    if args.file:
        custom_urls.extend(load_urls_from_file(args.file))
    if args.url:
        custom_urls.extend(args.url)

    # De-duplicate while keeping order
    start_items: List[Tuple[str, str, str]] = []
    seen = set()

    for t in builtin_targets:
        start_url = TARGET_START_URLS[t]
        if start_url not in seen:
            seen.add(start_url)
            start_items.append((t, start_url, t))

    for u in custom_urls:
        u_norm = normalize_url(u)
        if not is_probably_http_url(u_norm):
            logger.warning("Skip invalid URL: {}", u)
            continue
        if u_norm in seen:
            continue
        seen.add(u_norm)
        start_items.append(("custom", u_norm, "semantic"))

    if not start_items:
        logger.warning("No valid start URLs.")
        return

    nav_timeout = args.navigation_timeout_ms or cfg.navigation_timeout_ms
    concurrency = args.concurrency or cfg.concurrency
    max_depth = args.max_depth or cfg.max_depth

    sem = asyncio.Semaphore(concurrency)
    auth = AuthState(storage_state_path=args.storage_state or cfg.storage_state_path)
    storage_state = auth.resolved()
    factory = CrawlerFactory()

    phase = args.phase
    if phase == "both" and not args.playwright:
        logger.warning("both 模式深度阶段需要 --playwright；本次仅执行 API 目录。")
        phase = "discover"

    if phase == "deep" and not args.playwright:
        logger.error("--phase deep 必须配合 --playwright 使用浏览器深度爬取。")
        return

    catalog_paths: Optional[Tuple[Path, Path]] = None
    results: List[Any] = []

    logger.info(
        "phase={}, URLs={}, concurrency={}, max_depth={}, headless={}, playwright={}",
        phase,
        len(start_items),
        concurrency,
        max_depth,
        headless,
        args.playwright,
    )

    if phase == "discover" and not args.playwright:
        from robot_crawler.discovery.api_discover import discover_batch_api

        tok = _build_token_manager(cfg, args)
        raw_urls = [u for _, u, _ in start_items]
        hf_token = tok.next_hf(False)
        final_urls: List[str] = []
        for u in raw_urls:
            expanded = expand_hf_org_url_to_dataset_urls(u, token=hf_token)
            if expanded:
                final_urls.extend(expanded)
            else:
                final_urls.append(u)
        catalog_entries = discover_batch_api(
            final_urls,
            hf_token=hf_token,
            github_token=tok.next_github(False),
        )
        catalog_paths = write_catalog(catalog_entries, out_dir, prefix="dataset_catalog")
        logger.info("Catalog saved (API): {} and {}", catalog_paths[0], catalog_paths[1])
        print(f"CATALOG_JSONL={catalog_paths[0]}")
        print(f"CATALOG_CSV={catalog_paths[1]}")
        print(f"OUTPUT_DIR={out_dir}")
        return

    try:
        from playwright.async_api import async_playwright
    except ImportError as e:
        logger.error("未安装 playwright。请执行: pip install -r requirements-legacy.txt （或 pip install playwright）")
        raise SystemExit(1) from e

    async with async_playwright() as p:
        try:
            logger.info("Launching chromium: headless={}", headless)
            browser = await p.chromium.launch(headless=headless)
            logger.info("Chromium launched successfully.")
        except Exception as e:
            msg = str(e).lower()
            if "install" in msg and ("browser" in msg or "executable" in msg):
                logger.warning("Playwright browser missing; running install (chromium). Error: {}", e)
                subprocess.run(
                    [sys.executable, "-m", "playwright", "install", "chromium"],
                    check=False,
                )
                browser = await p.chromium.launch(headless=headless)
            else:
                raise

        try:
            # ----- 阶段一：目录（元数据 + README） -----
            if phase in ("discover", "both"):
                catalog_entries = await discover_batch(
                    browser,
                    sem,
                    start_items=start_items,
                    navigation_timeout_ms=nav_timeout,
                    storage_state=storage_state,
                    discover_expand=args.discover_expand,
                )
                catalog_paths = write_catalog(catalog_entries, out_dir, prefix="dataset_catalog")
                logger.info("Catalog saved: {} and {}", catalog_paths[0], catalog_paths[1])
                print(f"CATALOG_JSONL={catalog_paths[0]}")
                print(f"CATALOG_CSV={catalog_paths[1]}")

            # ----- 阶段二：选择性深度爬取 -----
            deep_tasks: List[Tuple[str, str, str]] = []

            if phase == "deep":
                if args.from_catalog:
                    cat_path = Path(args.from_catalog)
                    rows = load_catalog_jsonl(cat_path)
                    sel_urls = selection_from_file(Path(args.select_file)) if args.select_file else None
                    sel_ids = (
                        {x.strip() for x in args.select_entry_ids.split(",") if x.strip()}
                        if args.select_entry_ids
                        else None
                    )
                    picked = filter_catalog_for_deep(
                        rows,
                        deep_all=args.deep_all,
                        marked_only=args.deep_marked_only,
                        select_urls=sel_urls,
                        select_entry_ids=sel_ids,
                    )
                    if not picked:
                        logger.warning(
                            "深度阶段未选中任何目录项。请使用 --deep-all、--deep-marked-only、--select-file 或 --select-entry-ids。"
                        )
                    for r in picked:
                        url = (r.get("source_url") or "").strip()
                        if url:
                            deep_tasks.append(("catalog", url))
                else:
                    for item in start_items:
                        deep_tasks.append(item)

            elif phase == "both":
                if not catalog_paths:
                    logger.error("both 模式需要先完成目录写入")
                else:
                    rows = load_catalog_jsonl(catalog_paths[0])
                    sel_urls = selection_from_file(Path(args.select_file)) if args.select_file else None
                    sel_ids = (
                        {x.strip() for x in args.select_entry_ids.split(",") if x.strip()}
                        if args.select_entry_ids
                        else None
                    )
                    picked = filter_catalog_for_deep(
                        rows,
                        deep_all=args.deep_all,
                        marked_only=args.deep_marked_only,
                        select_urls=sel_urls,
                        select_entry_ids=sel_ids,
                    )
                    for r in picked:
                        url = (r.get("source_url") or "").strip()
                        if url:
                            deep_tasks.append(("catalog", url))
                    if not picked and (args.deep_all or args.deep_marked_only or args.select_file or args.select_entry_ids):
                        logger.warning("both 模式：目录中没有匹配的选中项用于深度爬取")

            if deep_tasks:
                from robot_crawler.crawlers.sites import TARGET_CRAWLER_CLASSES

                tasks = []
                for task in deep_tasks:
                    if len(task) == 2:
                        kind, start_url = task[0], task[1]
                    else:
                        kind, start_url, _ = task[0], task[1], task[2]
                    if kind in ("custom", "catalog"):
                        crawler_cls, tn = factory.pick(start_url)
                    else:
                        crawler_cls = TARGET_CRAWLER_CLASSES[kind]
                        tn = kind
                    tasks.append(
                        crawl_one(
                            browser,
                            sem,
                            crawler_cls=crawler_cls,
                            start_url=start_url,
                            target_name=tn,
                            debug=args.debug,
                            max_depth=max_depth,
                            navigation_timeout_ms=nav_timeout,
                            storage_state=storage_state,
                        )
                    )
                results = await asyncio.gather(*tasks)

        finally:
            try:
                await browser.close()
            except Exception:
                pass

    if results:
        json_path, csv_path = write_outputs(results, out_dir, args.out_prefix)
        logger.info("Saved deep crawl results: {} and {}", json_path, csv_path)
        print(f"OUTPUT_DIR={out_dir}")
        print(f"JSONL={json_path}")
        print(f"CSV={csv_path}")
    elif phase == "discover" and catalog_paths:
        print(f"OUTPUT_DIR={out_dir}")


def main() -> None:
    asyncio.run(main_async())


if __name__ == "__main__":
    main()

