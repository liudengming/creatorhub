"""Route reads of a bound Douyin account's own works to the configured source."""
from dataclasses import dataclass
import logging
from pathlib import Path

from sqlmodel import select

from app.browser import fetch_account_works, fetch_douyin_account_works_api
from app.browser.douyin_creator_analytics import fetch_douyin_creator_analytics
from app.browser.hub_works import fetch_douyin_creator_account_works
from app.db import get_session
from app.models import AccountWork
from app.platforms.douyin import cookie_from_state
from app.platforms.douyin.open_cli import DouyinOpenCliClient, find_douyin_open_cli, read_account_cli_meta
from app.risk import RiskCategory, classify_platform_error
from app.transport_matrix import douyin_client_environment, resolve_transport
from app.work_snapshots import (
    DOUYIN_CREATOR_ANALYTICS, douyin_creator_analytics, read_work_snapshot, serialize_work_snapshot,
)

CREATOR_WORKS_SOURCE = "creator"
ANALYTICS_WARNING_PREFIX = "creator_analytics_warning:"
log = logging.getLogger("creatorhub.works")


@dataclass(frozen=True)
class DouyinWorksRoute:
    source: str
    mode: str
    allow_cli: bool

    @classmethod
    def resolve(cls, cfg, account):
        return cls.from_transport(resolve_transport(cfg, "douyin", "account_works", account))

    @classmethod
    def from_transport(cls, transport):
        return cls(transport["works_source"], transport["effective_mode"], transport["allow_cli_for_works"])


@dataclass(frozen=True)
class DouyinWorksReadPolicy:
    cli_pages: int = 0
    cli_in_browser_mode: bool = False
    cli_empty_is_final: bool = False
    api_empty_is_final: bool = False
    allow_raw_cookie: bool = False
    report_browser_fallback: bool = False
    analytics_limit: int = 3


MANUAL_WORKS_READ = DouyinWorksReadPolicy(
    cli_pages=10, cli_empty_is_final=True, api_empty_is_final=True,
    report_browser_fallback=True, analytics_limit=8,
)
GROWTH_WORKS_READ = DouyinWorksReadPolicy(cli_pages=6, cli_in_browser_mode=True, allow_raw_cookie=True)
HEALTH_WORKS_READ = DouyinWorksReadPolicy()


async def _read_cli(cfg, account, pages):
    eng = cfg.engine
    if not (account.id is not None and eng.douyin_open_cli_enabled
            and eng.douyin_open_cli_use_for_account_works):
        return [], "cli_unavailable"
    path = eng.douyin_open_cli_path
    data_dir = Path(cfg.db_path).expanduser().resolve().parent
    if not (find_douyin_open_cli(path) and read_account_cli_meta(data_dir, account.id).get("logged_in")):
        return [], "cli_unavailable"
    client = DouyinOpenCliClient(
        binary_path=path, data_dir=data_dir, account_id=account.id,
        timeout_seconds=float(eng.douyin_open_cli_timeout_seconds or 120),
    )
    return await client.fetch_own_videos(max_pages=pages, count=30)


async def _enrich_creator_analytics(manager, identity, account_id, works, *, limit, recent_works):
    candidates = sorted(works, key=lambda work: work.get("create_time") or 0, reverse=True)
    if recent_works is not None:
        candidates = candidates[:min(100, recent_works or 100)]
    videos = {work["item_id"]: work for work in candidates if work.get("media_type") == "video"}
    if not videos:
        return ""

    checked = {}
    try:
        with get_session() as session:
            rows = session.exec(select(AccountWork.item_id, AccountWork.raw_json).where(
                AccountWork.account_id == account_id, AccountWork.platform == "douyin",
                AccountWork.item_id.in_(list(videos)),
            ))
            for item_id, raw_json in rows:
                analytics = douyin_creator_analytics(read_work_snapshot(raw_json))
                stamp = str(analytics.get("checked_at") or analytics.get("collected_at") or "")
                checked[item_id] = max(stamp, checked.get(item_id, ""))
    except Exception as exc:
        log.debug("读取抖音作品分析历史失败 account=%s: %s", account_id, type(exc).__name__)
    item_ids = sorted(videos, key=lambda item_id: checked.get(item_id, ""))[:limit]
    metrics_by_item, warning = await fetch_douyin_creator_analytics(manager, identity, item_ids)
    for item_id, metrics in metrics_by_item.items():
        work = videos[item_id]
        snapshot = read_work_snapshot(work["raw_json"])
        if snapshot:
            snapshot[DOUYIN_CREATOR_ANALYTICS] = metrics
            work["raw_json"] = serialize_work_snapshot(snapshot) or work["raw_json"]

    return warning


async def read_douyin_account_works(
    cfg, manager, account, identity, route: DouyinWorksRoute, policy: DouyinWorksReadPolicy,
    *, user_agent: str, max_pages: int = 14, recent_works: int | None = None, timeout: float | None = None,
) -> tuple[list[dict], str, str]:
    """Return normalized works, actual source and an error or partial warning."""
    block_media = cfg.engine.block_media_resources
    uid = account.sec_uid or ""
    if route.source == CREATOR_WORKS_SOURCE:
        if manager is None or identity is None:
            return [], CREATOR_WORKS_SOURCE, "浏览器未就绪，无法同步抖音创作者中心作品"
        target_items = None
        if recent_works is not None:
            # Extra rows allow for older pinned works at the top of the list.
            target_items = min(100, recent_works or 100) + 12
            max_pages = (target_items + 11) // 12 + 1
        works, error = await fetch_douyin_creator_account_works(
            manager, identity, max_pages=max_pages, block_media=block_media, target_items=target_items,
        )
        if works and not error:
            try:
                warning = await _enrich_creator_analytics(
                    manager, identity, account.id, works, limit=policy.analytics_limit, recent_works=recent_works,
                )
            except Exception as exc:
                log.debug("补采抖音作品分析失败 account=%s: %s", account.id, type(exc).__name__)
                warning = "抖音作品分析读取失败"
            if warning:
                error = ANALYTICS_WARNING_PREFIX + warning
        return works, CREATOR_WORKS_SOURCE, error

    if route.allow_cli and policy.cli_pages and (
        route.mode in {"api", "hybrid"} or policy.cli_in_browser_mode
    ):
        pages = min(policy.cli_pages, max_pages)
        works, error = await _read_cli(cfg, account, pages)
        if not error and (works or policy.cli_empty_is_final):
            return works, "open_cli", "" if works else "empty_confirmed"
        if error and error != "cli_unavailable":
            log.info("抖音官方 CLI 读取失败（账号 #%s）：%s", account.id, error[:120])

    source = "browser"
    if route.mode in {"api", "hybrid"}:
        cookie = cookie_from_state(account.storage_state or account.creator_storage_state or "")
        if not cookie and policy.allow_raw_cookie:
            cookie = account.cookie or ""
        works, error = await fetch_douyin_account_works_api(
            cookie, user_agent, uid, timeout=timeout if timeout is not None else cfg.engine.request_timeout_seconds,
            proxy=account.proxy or "", environment=douyin_client_environment(identity or account),
        )
        if works or route.mode == "api" or (policy.api_empty_is_final and error == "empty"):
            return works, "api", error
        if error and classify_platform_error(error)[0] in {RiskCategory.AUTH, RiskCategory.RISK}:
            return works, "api", error
        if manager is None or identity is None:
            return works, "api", error or "浏览器未就绪"
        log.debug("抖音作品 API 未返回作品（账号 #%s），回退个人主页：%s", account.id, error)
        if policy.report_browser_fallback:
            source = "browser_fallback"

    if manager is None or identity is None:
        return [], source, "浏览器未就绪"
    works, error = await fetch_account_works(
        manager, identity, "douyin", uid, max_scrolls=max_pages, block_media=block_media,
    )
    return works, source, error
