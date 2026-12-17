"""Read creator-only playback metrics from the work analytics view."""

import asyncio
from contextlib import suppress
from datetime import datetime, timezone
import logging
import re
from urllib.parse import urlsplit

from app.browser.douyin_auth import douyin_login_prompt_visible
from app.browser.human_interaction import human_click_first

_ORIGIN = "https://creator.douyin.com"
_DETAIL_PATH = "/creator-micro/work-management/work-detail/"
_PERCENT = r"(?:[<>＜＞≤≥]\s*)?\d+(?:\.\d+)?\s*[%％]"
_DURATION = r"(?:\d+(?:\.\d+)?\s*(?:秒|s)|\d+\s*(?:分钟|分)\s*(?:\d+(?:\.\d+)?\s*秒)?|\d{1,2}:\d{2}(?::\d{2})?)"
_METRICS = (
    ("completion_rate", r"(?:整体)?完播率", _PERCENT),
    ("bounce_rate_2s", r"(?:前)?2\s*(?:秒|s)\s*跳出率", _PERCENT),
    ("completion_rate_5s", r"(?:前)?5\s*(?:秒|s)\s*完播率", _PERCENT),
    ("average_play_duration", r"平均(?:播放|观看)时长", _DURATION),
    ("cover_click_rate", r"封面点击率", _PERCENT),
)
_log = logging.getLogger("creatorhub.works")


def parse_douyin_analytics(text: str) -> dict[str, str]:
    """Only accept labeled values with explicit units, preserving displayed precision."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    result = {}
    for index, line in enumerate(lines):
        for field, label, value in _METRICS:
            if field in result:
                continue
            match = re.fullmatch(rf"{label}\s*[:：]?\s*({value})", line, re.IGNORECASE)
            if not match and index + 1 < len(lines) and re.fullmatch(rf"{label}\s*[:：]?", line, re.IGNORECASE):
                match = re.fullmatch(rf"({value})", lines[index + 1], re.IGNORECASE)
            if match:
                result[field] = match.group(1)
    return result


def _on_work_detail(page, item_id: str) -> bool:
    url = urlsplit(page.url)
    return (
        (url.scheme, url.netloc) == ("https", "creator.douyin.com")
        and url.path.rstrip("/") == _DETAIL_PATH + item_id
    )


async def _read_metrics(page, item_id: str, expected: set[str]) -> dict[str, str]:
    metrics: dict[str, str] = {}
    for delay in (0, 0.4, 0.7, 1.1, 1.4):
        await asyncio.sleep(delay)
        if not _on_work_detail(page, item_id):
            return {}
        text = await page.locator("body").inner_text(timeout=1500)
        metrics.update(parse_douyin_analytics(text))
        if expected <= metrics.keys():
            break
    return metrics


async def fetch_douyin_creator_analytics(manager, identity, item_ids: list[str]) -> tuple[dict[str, dict], str]:
    """Best-effort enrichment with a single page and a bounded per-sync budget."""
    results = {}
    warning = ""
    page = None
    try:
        async with asyncio.timeout(35):
            page = await manager.new_page(identity, block_media=True)
            for item_id in item_ids:
                if not (item_id.isascii() and item_id.isdecimal()):
                    continue
                try:
                    response = await page.goto(
                        f"{_ORIGIN}{_DETAIL_PATH}{item_id}", wait_until="domcontentloaded", timeout=8000,
                    )
                    if response and response.status in (403, 429):
                        warning = f"抖音作品分析读取受限（HTTP {response.status}）"
                        break
                    if (response and response.status == 401) or await douyin_login_prompt_visible(page) is True:
                        warning = "请在账号矩阵补登抖音创作者中心后重新同步作品分析"
                        break
                    if response and response.status >= 400:
                        warning = f"抖音作品分析读取失败（HTTP {response.status}）"
                        continue
                    if not _on_work_detail(page, item_id):
                        warning = "抖音作品分析页已跳转，部分指标读取失败"
                        continue
                    metrics = await _read_metrics(page, item_id, {"completion_rate", "bounce_rate_2s"})
                    traffic_metrics = {"completion_rate_5s", "average_play_duration"}
                    if not traffic_metrics <= metrics.keys():
                        if await human_click_first(page, (
                            '[role="tab"]:text-is("流量分析")', 'button:text-is("流量分析")', 'text="流量分析"',
                        ), timeout=1200):
                            metrics.update(await _read_metrics(page, item_id, traffic_metrics))
                    checked_at = datetime.now(timezone.utc).isoformat()
                    results[item_id] = {"checked_at": checked_at}
                    if metrics:
                        results[item_id].update(metrics, collected_at=checked_at)
                except Exception as exc:
                    warning = "部分抖音作品分析指标读取失败"
                    _log.debug("抖音作品分析读取失败 item=%s: %s", item_id, type(exc).__name__)
    except Exception as exc:
        warning = "抖音作品分析读取超时" if isinstance(exc, TimeoutError) else "抖音作品分析读取失败"
        _log.debug("抖音作品分析采集中止: %s", type(exc).__name__)
    finally:
        if page is not None:
            with suppress(Exception):
                await manager.finish_page(identity, page)
    return results, warning
