"""Remote controls for the page owned by a single interactive login task."""

from __future__ import annotations

import asyncio
from base64 import b64decode
from contextlib import suppress
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import secrets
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from patchright.async_api import Error as BrowserError, Page

from app import runtime
from app.db import get_session
from app.models import DouyinAccount
from app.services.login_flows import _validate_login_browser_backend, _validate_prelogin_fingerprint
from app.services.login_strategies import login_strategy, relogin_uses_creator, remote_login_scopes
from app.services.login_tasks import LoginStatus, LoginTask, RemoteInteraction, TERMINAL, start_login

router = APIRouter()
LEASE_SECONDS = 360
RECONNECT_SECONDS = 5
ASSETS = Path(__file__).resolve().parents[1] / "web" / "remote-login"
KEYS = {
    "Backspace", "Tab", "Enter", "Escape", "Delete", "Home", "End",
    "PageUp", "PageDown", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown",
    "ControlOrMeta+a", "ControlOrMeta+z", "ControlOrMeta+Shift+z", "Shift+Tab",
}
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "img-src blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
}


@dataclass
class RemoteLogin:
    host: str
    origin: str
    connected: bool = False
    claimed: bool = False
    outcome: str = ""
    pages: list[Page] = field(default_factory=list)
    task: LoginTask | None = field(default=None, repr=False)
    disconnect_timer: asyncio.TimerHandle | None = field(default=None, repr=False)
    token: str = field(default="", repr=False)

    def set_page(self, page: Page) -> None:
        if page in self.pages:
            return
        self.pages.append(page)
        page.on("popup", self.set_page)

    def allows(self, page: Page) -> bool:
        url = urlsplit(page.url)
        host = url.hostname or ""
        domain = self.host
        return url.scheme == "https" and (host == domain or host.endswith("." + domain))

    def current_page(self) -> Page | None:
        for page in reversed(self.pages):
            if not page.is_closed():
                return page if self.allows(page) else None
        return None

    def finish(self, result: dict) -> None:
        status = result.get("status")
        self.outcome = (
            "error" if status == "confirmed" and result.get("profile_status") == "invalid"
            else status if status in TERMINAL
            else "expired"
        )
        for page in self.pages:
            with suppress(Exception):
                page.remove_listener("popup", self.set_page)
        self.pages.clear()
        if self.disconnect_timer:
            self.disconnect_timer.cancel()
            self.disconnect_timer = None

        asyncio.get_running_loop().call_later(LEASE_SECONDS, _expire, self)

    async def cancel(self) -> None:
        if self.task:
            await self.task.cancel()


_sessions: dict[str, RemoteLogin] = {}
_sessions_by_task: dict[str, RemoteLogin] = {}


def _expire(session: RemoteLogin):
    _sessions.pop(session.token, None)
    _sessions_by_task.pop(session.task.id, None)
    runtime.login_tasks.pop(session.task.id, None)


@router.get("/api/login/remote/capabilities")
async def remote_login_capabilities():
    if os.environ.get("CREATORHUB_DESKTOP") == "1":
        return {}
    return remote_login_scopes()


@router.post("/api/login/remote/start")
async def start_remote_login(
    request: Request, platform: str,
    account_id: int | None = None,
    scope: Literal["auto", "read", "creator"] = "auto",
    proxy: str = "auto",
    browser_backend: str = "default",
    browser_runtime_id: str = "",
    fingerprint: dict | None = None,
):
    if os.environ.get("CREATORHUB_DESKTOP") == "1":
        raise HTTPException(404, "桌面版请使用本机扫码登录")
    if browser_backend == "adspower":
        raise HTTPException(409, "AdsPower 环境请使用本机扫码")
    if runtime.browser is None:
        raise HTTPException(503, "浏览器未就绪")
    scopes = remote_login_scopes().get(platform, ())
    if not scopes:
        raise HTTPException(400, "该平台暂未支持远程登录")
    if scope != "auto" and scope not in scopes:
        raise HTTPException(400, "该登录范围暂未支持远程登录")
    creator = "creator" in scopes and scope != "read"
    if account_id is not None:
        with get_session() as db:
            account = db.get(DouyinAccount, account_id)
            if account is None or account.platform != platform:
                raise HTTPException(404, "未找到该平台账号")
            if not (account.sec_uid or account.douyin_id):
                raise HTTPException(409, "该账号缺少可核验的平台 ID，请先本机补登并刷新资料")
            if account.browser_backend == "adspower":
                raise HTTPException(409, "该账号使用 AdsPower，请使用本机补登")
            creator = relogin_uses_creator(account, scope)

    strategy = login_strategy(platform, creator)
    if not strategy.remote_host or not strategy.verify_profile:
        raise HTTPException(400, "该登录范围暂未支持远程登录")
    browser_backend, browser_runtime_id = _validate_login_browser_backend(
        browser_backend, browser_runtime_id, platform=platform)
    fingerprint_overrides = _validate_prelogin_fingerprint(
        fingerprint, browser_backend, browser_runtime_id)
    origin = os.getenv("CREATORHUB_REMOTE_LOGIN_ORIGIN", "").strip().rstrip("/")
    if origin:
        try:
            parsed = urlsplit(origin)
            port = parsed.port
            valid = (
                parsed.scheme == "https" and parsed.hostname and ":" not in parsed.hostname and not parsed.username
                and not parsed.password and not parsed.path and not parsed.query and not parsed.fragment
            )
        except ValueError:
            valid = False
        if not valid:
            raise HTTPException(503, "远程登录地址必须是 HTTPS 源，例如 https://login.example.com")
        host = parsed.hostname
        origin = f"https://{host}" + (f":{port}" if port and port != 443 else "")
    else:
        origin = str(request.base_url).rstrip("/")
    session = RemoteLogin(strategy.remote_host, origin)
    result, task = await start_login(
        platform=platform, creator=creator, hint="请打开远程登录链接", account_id=account_id,
        interaction=RemoteInteraction(session.set_page, session.finish),
        proxy_choice=proxy, browser_backend=browser_backend,
        browser_runtime_id=browser_runtime_id, fingerprint_overrides=fingerprint_overrides,
    )
    session.task = task
    token = secrets.token_urlsafe(32)
    session.token = token
    _sessions[token] = session
    _sessions_by_task[task.id] = session

    return {
        **result,
        "url": f"{origin}/remote-login/#{token}",
        "local_only": not bool(os.getenv("CREATORHUB_REMOTE_LOGIN_ORIGIN", "").strip()),
    }


@router.get("/api/login/remote/status")
async def remote_login_status(task_id: str):
    session = _sessions_by_task.get(task_id)
    if session is None:
        return {"status": "expired", "claimed": False, "remaining_seconds": 0}
    remaining = session.task.remaining_seconds if not session.outcome else 0
    task = session.task.state
    status = task.get("status", LoginStatus.WAITING)
    # Report the terminal result after the login runner releases its resources.
    if status in TERMINAL and not session.outcome:
        status = LoginStatus.WAITING
    return {
        "status": session.outcome or status,
        "claimed": session.claimed,
        "connected": session.connected,
        "remaining_seconds": remaining,
        "queue_position": task.get("queue_position"),
        "error": task.get("error", "") if session.outcome == "error" else "",
    }


@router.post("/api/login/remote/cancel")
async def cancel_remote_login(task_id: str):
    session = _sessions_by_task.get(task_id)
    if session:
        await session.cancel()
    return {"status": (session.outcome or session.task.state.get("status")) if session else "expired"}


@router.get("/remote-login/", include_in_schema=False)
async def remote_login_page():
    return FileResponse(ASSETS / "index.html", media_type="text/html", headers=HEADERS)


@router.get("/remote-login/{asset}", include_in_schema=False)
async def remote_login_asset(asset: Literal["screen.js", "screen.css"]):
    media_type = "text/javascript" if asset == "screen.js" else "text/css"
    return FileResponse(ASSETS / asset, media_type=media_type, headers=HEADERS)


def _bounded_number(value, lower, upper):
    if type(value) not in (int, float) or not lower <= value <= upper:
        return None
    return value


@router.websocket("/remote-login/socket")
async def remote_login_socket(socket: WebSocket):
    await socket.accept()
    try:
        token = await asyncio.wait_for(socket.receive_text(), timeout=5)
    except asyncio.TimeoutError:
        await socket.close(code=1008)
        return
    except (WebSocketDisconnect, KeyError):
        return
    session = _sessions.get(token)
    if (
        not session or session.connected or (session.task.cancelling and not session.outcome)
        or socket.headers.get("origin") != session.origin
    ):
        await socket.close(code=1008)
        return

    session.connected = True
    if session.disconnect_timer:
        session.disconnect_timer.cancel()
        session.disconnect_timer = None
    if not session.claimed:
        session.claimed = True
        resume = secrets.token_urlsafe(32)
        _sessions.pop(token, None)
        _sessions[resume] = session
        session.token = resume
        try:
            await socket.send_json({"resume": resume})
        except (RuntimeError, WebSocketDisconnect, OSError):
            _sessions.pop(resume, None)
            _sessions[token] = session
            session.token = token
            session.claimed = False
            session.connected = False
            return
    frame_page: Page | None = None
    width = height = 0
    pressed_page: Page | None = None
    generation = 0
    desired_size: tuple[int, int] | None = None
    applied_size: tuple[int, int] | None = None

    async def stream():
        nonlocal frame_page, width, height, generation, applied_size
        capture = None
        try:
            while True:
                if session.outcome:
                    await socket.send_json({"status": session.outcome})
                    return
                status = session.task.state.get("status", LoginStatus.WAITING)
                saving = status in TERMINAL | {LoginStatus.VALIDATING, LoginStatus.PERSISTED}
                page = None if saving else session.current_page()
                if page is not frame_page:
                    if capture is not None:
                        with suppress(BrowserError, asyncio.TimeoutError):
                            await asyncio.wait_for(capture.detach(), timeout=1)
                        capture = None
                    frame_page = page
                    applied_size = None
                    generation += 1
                if page is None:
                    await socket.send_json({
                        "status": "persisted" if saving else "queued" if status == LoginStatus.QUEUED else "waiting",
                        "queue_position": session.task.state.get("queue_position"),
                    })
                else:
                    try:
                        target = desired_size
                        if target and target != applied_size and pressed_page is None:
                            generation += 1
                            await page.set_viewport_size({"width": target[0], "height": target[1]})
                            applied_size = target
                        size = page.viewport_size
                        if size is None:
                            size = await page.evaluate("({width: innerWidth, height: innerHeight})")
                        if capture is None:
                            capture = await asyncio.wait_for(page.context.new_cdp_session(page), timeout=2.5)
                        # Read the compositor directly to avoid toggling styles and
                        # hiding the caret in the visible login page on every frame.
                        result = await asyncio.wait_for(capture.send("Page.captureScreenshot", {
                            "format": "jpeg", "quality": 88, "fromSurface": True,
                        }), timeout=2.5)
                        shot = b64decode(result["data"])
                        if session.current_page() is page:
                            width, height = size["width"], size["height"]
                            await socket.send_json({
                                "generation": generation, "width": width, "height": height,
                            })
                            await socket.send_bytes(shot)
                    except (BrowserError, asyncio.TimeoutError):
                        pass
                await asyncio.sleep(0.12 if page is not None else 0.6)
        finally:
            if capture is not None:
                with suppress(BrowserError, asyncio.TimeoutError):
                    await asyncio.wait_for(capture.detach(), timeout=1)

    async def input_loop():
        nonlocal pressed_page, desired_size
        while True:
            raw = await socket.receive_text()
            if len(raw) > 8192:
                return
            try:
                command = json.loads(raw)
            except ValueError:
                return
            if not isinstance(command, dict):
                return
            action = command.get("action")
            if action == "resize":
                w, h = command.get("width"), command.get("height")
                if type(w) is int and type(h) is int and 320 <= w <= 1920 and 360 <= h <= 1200:
                    desired_size = (w, h)
                continue
            page = frame_page
            if (
                page is None or session.current_page() is not page
                or command.get("generation") != generation
                or session.outcome or session.task.cancelling
                or session.task.state.get("status") in TERMINAL | {"validating", "persisted"}
            ):
                continue
            try:
                if action in ("move", "down", "up", "scroll"):
                    x = _bounded_number(command.get("x"), 0, width)
                    y = _bounded_number(command.get("y"), 0, height)
                    if x is None or y is None:
                        continue
                    await page.mouse.move(x, y)
                    if action == "down" and pressed_page is None:
                        await page.mouse.down()
                        pressed_page = page
                    elif action == "up" and pressed_page is not None:
                        await pressed_page.mouse.up()
                        pressed_page = None
                    elif action == "scroll":
                        dx = _bounded_number(command.get("dx"), -2000, 2000)
                        dy = _bounded_number(command.get("dy"), -2000, 2000)
                        if dx is not None and dy is not None:
                            await page.mouse.wheel(dx, dy)
                elif action == "key":
                    key = command.get("key")
                    if isinstance(key, str) and key in KEYS:
                        await page.keyboard.press(key)
                elif action == "text":
                    value = command.get("text")
                    if isinstance(value, str) and 0 < len(value) <= 2048:
                        await page.keyboard.insert_text(value)
            except BrowserError:
                continue

    tasks = [asyncio.create_task(stream()), asyncio.create_task(input_loop())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
            if pressed_page is not None and not pressed_page.is_closed():
                try:
                    await pressed_page.mouse.up()
                except BrowserError:
                    pass
        finally:
            session.connected = False
            if session.task.cancellable and not session.outcome:
                session.disconnect_timer = asyncio.get_running_loop().call_later(
                    RECONNECT_SECONDS, lambda: asyncio.create_task(session.cancel()),
                )
        try:
            await socket.close()
        except (RuntimeError, WebSocketDisconnect):
            pass
