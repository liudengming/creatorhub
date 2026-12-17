"""Read the signed-in account's works from Douyin's creator dashboard."""
import asyncio
from contextlib import suppress
import json
import logging
import re
import time
from urllib.parse import urlencode, urlsplit

from patchright.async_api import Error as BrowserError, TimeoutError as BrowserTimeoutError

from app.browser.douyin_auth import douyin_login_prompt_visible
from app.browser.manager import BrowserProfileConflictError
from app.platforms.douyin.publish import MANAGE_URL

_SESSION_REQUIRED = "creator_session_required:请在账号矩阵重新扫码登录抖音创作者中心"
_LIST_PATH = "/janus/douyin/creator/pc/work_list"
_log = logging.getLogger("creatorhub.works")
_INTERRUPTED_REQUEST = ("failed to fetch", "execution context was destroyed", "net::err_aborted")
_FETCH_LIST = """async path => {
    if (location.origin !== 'https://creator.douyin.com') return { redirected: true };
    const response = await fetch(path, {
        credentials: 'same-origin', mode: 'same-origin', redirect: 'manual',
        signal: AbortSignal.timeout(12000)
    });
    return {
        status: response.status,
        redirected: response.type === 'opaqueredirect',
        body: response.ok ? await response.text() : ''
    };
}"""


async def _request_creator_works(page, query: str):
    path = f"{_LIST_PATH}?{query}"
    try:
        return await page.evaluate(_FETCH_LIST, path)
    except BrowserError as exc:
        if not any(marker in str(exc).lower() for marker in _INTERRUPTED_REQUEST):
            raise
        # The creator SPA can replace its initial document while the first request is in flight.
        await asyncio.sleep(1)
        url = urlsplit(page.url)
        if (url.scheme, url.netloc) != ("https", "creator.douyin.com") or (
            await douyin_login_prompt_visible(page) is True
        ):
            return {"redirected": True}
        return await page.evaluate(_FETCH_LIST, path)


def _creator_works_failure(exc: Exception, stage: str) -> str:
    if isinstance(exc, BrowserProfileConflictError):
        detail = "账号浏览器正被其他进程占用"
    elif isinstance(exc, BrowserTimeoutError):
        detail = "network_error:浏览器操作超时"
    elif isinstance(exc, json.JSONDecodeError):
        detail = "作品列表接口响应不是有效 JSON"
    else:
        message = str(exc).lower()
        net_error = re.search(r"net::err_[a-z_0-9]+", message)
        if net_error:
            detail = net_error.group().upper()
        elif "failed to fetch" in message:
            detail = "network_error:浏览器未能完成作品列表请求"
        elif "timeouterror" in message or "signal timed out" in message:
            detail = "network_error:作品列表请求超时"
        elif "execution context was destroyed" in message:
            detail = "页面跳转中断了作品列表请求"
        elif "has been closed" in message:
            detail = "浏览器窗口或标签页已关闭"
        else:
            detail = type(exc).__name__
    return f"获取抖音创作者中心作品失败（{stage}）：{detail}"


async def fetch_douyin_creator_works(manager, identity, *, max_pages, block_media=False, target_items=None):
    """Fetch cursor pages inside the existing account browser and retain raw items."""
    collected = {}
    page = None
    cursor = "0"
    cursors = {cursor}
    page_limit = max(1, min(30, int(max_pages)))
    invalid_items = False
    stage = "打开浏览器"
    try:
        page = await manager.new_page(identity, block_media=block_media)
        stage = "打开作品管理页"
        await page.goto(MANAGE_URL, wait_until="domcontentloaded", timeout=30000)
        for index in range(page_limit):
            stage = f"读取第 {index + 1} 页作品"
            url = urlsplit(page.url)
            if (url.scheme, url.netloc) != ("https", "creator.douyin.com") or (
                index == 0 and await douyin_login_prompt_visible(page) is True
            ):
                return list(collected.values()), _SESSION_REQUIRED
            query = urlencode({
                "status": 0, "count": 12, "max_cursor": cursor,
                "scene": "star_atlas", "device_platform": "android", "aid": 1128,
            })
            response = await _request_creator_works(page, query)
            if response["redirected"] or response["status"] == 401:
                return list(collected.values()), _SESSION_REQUIRED
            status = response["status"]
            if status != 200:
                return list(collected.values()), f"抖音创作者中心作品接口返回 HTTP {status}"
            payload = json.loads(response["body"])
            code = payload.get("status_code") if isinstance(payload, dict) else None
            if code in (8, "8"):
                return list(collected.values()), _SESSION_REQUIRED
            if isinstance(payload, dict) and payload.get("verify_check"):
                return list(collected.values()), "verification_required:请在抖音创作者中心完成安全验证"
            if code not in (0, "0"):
                return list(collected.values()), f"抖音创作者中心作品接口返回异常（status_code={code}）"
            items = payload.get("aweme_list")
            if not isinstance(items, list):
                return list(collected.values()), "抖音创作者中心作品列表结构无法识别"
            for item in items:
                item_id = str(item.get("aweme_id") or "").strip() if isinstance(item, dict) else ""
                if not item_id:
                    invalid_items = True
                    continue
                # 管理列表可能包含尚未到发布时间的定时作品。
                created = str(item.get("create_time") or "")
                if created.isdigit() and int(created) > time.time():
                    continue
                collected[item_id] = item
            has_more = payload.get("has_more")
            if has_more in (False, 0, "0", "false"):
                if invalid_items:
                    return list(collected.values()), "部分抖音创作者中心作品缺少 ID"
                return list(collected.values()), "" if collected else "empty_confirmed"
            if target_items and len(collected) >= target_items and not invalid_items:
                return list(collected.values()), ""
            cursor = str(payload.get("max_cursor") or "")
            if has_more not in (True, 1, "1", "true") or not cursor or cursor in cursors:
                return list(collected.values()), "抖音创作者中心未返回有效的后续作品游标"
            cursors.add(cursor)
            if index + 1 < page_limit:
                await asyncio.sleep(1.3)
        return list(collected.values()), f"已达到单次采集上限（{page_limit} 页），后续作品未同步"
    except Exception as exc:
        error = _creator_works_failure(exc, stage)
        _log.warning("抖音作品同步 account=%s: %s", getattr(identity, "account_id", None), error)
        return list(collected.values()), error
    finally:
        if page is not None:
            with suppress(Exception):
                await manager.finish_page(identity, page)
