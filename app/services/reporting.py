"""Durable desktop reporting and server-side processing."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from cryptography.fernet import Fernet
from sqlalchemy import text, update
from sqlmodel import Session, select

from app import runtime
from app.db import get_session
from app.models import DouyinAccount, ReportedAccountSession, ReportingEvent
from app.services.account_sessions import (
    find_session_account, persist_account_session, platform_session_state, session_adapter, session_scope,
)

SESSION_EVENT = "account.session.upserted"
INGEST_PATH = "/api/ingest/v1/events"
MAX_BODY = 256 * 1024
LEASE_SECONDS = 120
log = logging.getLogger("creatorhub.reporting")


class RejectedReport(Exception):
    """The report cannot be applied by retrying."""


def _desktop() -> bool:
    return os.getenv("CREATORHUB_DESKTOP") == "1"


def reporting_token() -> str:
    token = os.getenv("CREATORHUB_REPORT_TOKEN", "")
    return token if len(token) >= 32 and token.isascii() and not any(c.isspace() for c in token) else ""


def receiver_enabled() -> bool:
    settings = getattr(runtime.cfg, "reporting", None)
    return bool(settings and settings.receive_enabled and not _desktop())


def _cipher() -> Fernet:
    return Fernet(os.environ["CREATORHUB_REPORT_KEY"])


def receiver_configured() -> bool:
    try:
        _cipher()
    except (KeyError, ValueError):
        return False
    return True


def _desktop_endpoint() -> str:
    settings = getattr(runtime.cfg, "reporting", None)
    endpoint = settings.endpoint.strip() if settings and _desktop() else ""
    parts = urlsplit(endpoint)
    if not endpoint:
        return ""
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment
            or not parts.path.endswith(INGEST_PATH)):
        raise ValueError("Invalid desktop reporting endpoint")
    return endpoint


def enqueue_login(session: Session, account: DouyinAccount, *, creator: bool, state: str) -> None:
    """Queue a successful local login without making network calls."""
    platform = account.platform
    scope = session_scope(platform, creator)
    if not session_adapter(platform, scope):
        return
    try:
        if not _desktop_endpoint() or not reporting_token():
            return
        event_id = str(uuid4())
        payload = {
            "id": event_id,
            "type": SESSION_EVENT,
            "platform": platform,
            "scope": scope,
            "account_id": account.sec_uid,
            "user_agent": account.ua,
            "observed_at": time.time_ns(),
            "state": platform_session_state(platform, state),
        }
        encrypted = _cipher().encrypt(json.dumps(payload).encode()).decode()
        if len(encrypted) > MAX_BODY - 1024:
            raise RejectedReport("report_too_large")
        with session.begin_nested():
            session.add(ReportingEvent(id=event_id, direction="out", kind=SESSION_EVENT,
                                       encrypted_payload=encrypted))
    except Exception:
        log.warning("扫码已完成，上报记录写入失败")


def accept_report(event_id: str, kind: str, encrypted: str) -> None:
    from sqlalchemy.dialects.sqlite import insert

    with get_session() as session:
        session.exec(insert(ReportingEvent).values(
            id=event_id, direction="in", kind=kind, encrypted_payload=encrypted,
            status="pending", attempts=0, eligible_at=0, lease="", error="",
        ).on_conflict_do_nothing(index_elements=["id"]))
        session.commit()


def _claim(direction: str) -> tuple[str, str, str, str, int] | None:
    now = time.time()
    table = ReportingEvent
    with get_session() as session:
        due = select(table.id).where(
            table.direction == direction, table.status == "pending", table.eligible_at <= now,
        ).order_by(table.eligible_at, table.id).limit(1).scalar_subquery()
        claimed = session.execute(update(table).where(table.id == due).values(
            lease=uuid4().hex, eligible_at=now + LEASE_SECONDS, attempts=table.attempts + 1,
        ).returning(table.id, table.kind, table.encrypted_payload, table.lease, table.attempts)).first()
        session.commit()
        return tuple(claimed) if claimed else None


def _finish(event_id: str, lease: str, *, error: str = "", retry: float = 0) -> None:
    values = {"error": error, "lease": ""}
    if retry:
        values["eligible_at"] = time.time() + retry
    else:
        values.update(status="failed" if error else "done", encrypted_payload="", eligible_at=time.time())
    with get_session() as session:
        session.execute(update(ReportingEvent).where(
            ReportingEvent.id == event_id, ReportingEvent.lease == lease,
        ).values(**values))
        session.commit()


async def _save_account_session(payload: dict) -> None:
    from app.browser.manager import _bridge_cookies

    platform, scope = payload.get("platform"), payload.get("scope")
    if platform == "shipinhao" and scope in ("read", "creator"):
        scope = "shared"
    expected_id = payload.get("account_id")
    observed_at = payload.get("observed_at")
    if (not isinstance(platform, str) or not isinstance(scope, str)
            or not isinstance(expected_id, str) or type(observed_at) is not int
            or not 0 < observed_at < time.time_ns() + 300_000_000_000):
        raise RejectedReport("unsupported_session")
    adapter = session_adapter(platform, scope)
    if adapter is None:
        raise RejectedReport("unsupported_session")
    try:
        state = platform_session_state(platform, payload["state"])
    except (TypeError, KeyError, ValueError) as exc:
        raise RejectedReport("invalid_session_state") from exc
    user_agent = payload.get("user_agent", "")
    if not isinstance(user_agent, str) or len(user_agent) > 1024 or any(c in user_agent for c in "\r\n"):
        raise RejectedReport("invalid_user_agent")
    identity, error = await adapter.verify(platform, state, user_agent)
    if error == "logged_out" or (error or "").startswith((
        "logged_out:", "creator_session_required:", "verification_required:",
    )):
        raise RejectedReport("session_requires_login")
    if error:
        raise RuntimeError("profile_unavailable")
    platform_id = identity.get("sec_uid")
    if not platform_id:
        raise RejectedReport("identity_unconfirmed")
    if expected_id and platform_id != expected_id:
        raise RejectedReport("account_mismatch")

    manager = runtime.browser
    browser_identity = await asyncio.to_thread(
        _persist_reported_session, platform, scope, platform_id, observed_at,
        user_agent, identity, state, adapter.fields, manager,
    )
    if browser_identity is not None:
        try:
            await manager.apply_committed_login_cookies(browser_identity, _bridge_cookies((state,)))
        except Exception:
            log.warning("账号会话已保存，无法立即更新服务端浏览器上下文")


def _persist_reported_session(platform, scope, platform_id, observed_at, user_agent, identity, state, fields, manager):
    with get_session() as session:
        # Serialize the lookup, account write and watermark update across SQLite workers.
        session.execute(text("BEGIN IMMEDIATE"))
        key = f"{platform}:{scope}:{platform_id}"
        watermark = session.get(ReportedAccountSession, key)
        if watermark and watermark.observed_at >= observed_at:
            return
        account = find_session_account(session, platform, sec_uid=platform_id)
        if account is None:
            account = DouyinAccount(platform=platform, sec_uid=platform_id, identity_mode="native",
                                    ua=user_agent)
        account.status = "active"
        if platform == "xhs":
            if scope == "creator":
                account.xhs_creator_expired = False
            else:
                account.xhs_read_expired = False
        account.keepalive_note = "桌面登录态已同步"
        for name, value in identity.items():
            if value:
                setattr(account, name, value)
        persist_account_session(session, account, state, fields=fields)
        if watermark is None:
            watermark = ReportedAccountSession(account_key=key, observed_at=0, account_id=account.id)
        watermark.observed_at = observed_at
        watermark.account_id = account.id
        session.add(watermark)
        browser_identity = manager.identity_for(account) if manager is not None else None
        session.commit()
        return browser_identity


HANDLERS = {SESSION_EVENT: _save_account_session}


async def _worker(direction: str, endpoint: str = "") -> None:
    cipher = _cipher()
    async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
        while True:
            try:
                event = await asyncio.to_thread(_claim, direction)
                if event is None:
                    await asyncio.sleep(1)
                    continue
                event_id, kind, encrypted, lease, attempts = event
                try:
                    if direction == "out":
                        response = await client.post(endpoint, headers={
                            "Authorization": f"Bearer {reporting_token()}",
                        }, json={"id": event_id, "type": kind, "version": 1, "payload": encrypted})
                        if response.status_code in {400, 413, 422}:
                            raise RejectedReport("receiver_rejected")
                        if response.status_code != 202:
                            raise RuntimeError("receiver_unavailable")
                    else:
                        try:
                            payload = json.loads(cipher.decrypt(encrypted.encode()))
                            if payload["id"] != event_id or payload["type"] != kind:
                                raise ValueError
                        except Exception as exc:
                            raise RejectedReport("invalid_payload") from exc
                        await asyncio.wait_for(HANDLERS[kind](payload), timeout=60)
                except RejectedReport as exc:
                    await asyncio.to_thread(_finish, event_id, lease, error=str(exc))
                except Exception:
                    retry = min(900, 2 ** min(attempts, 9)) + random.random()
                    await asyncio.to_thread(_finish, event_id, lease, error="temporary_failure",
                                            retry=retry if attempts < 12 else 0)
                else:
                    await asyncio.to_thread(_finish, event_id, lease)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("上报队列暂时不可用")
                await asyncio.sleep(3)


def start_workers() -> list[asyncio.Task]:
    try:
        endpoint = _desktop_endpoint()
        receiving = receiver_enabled()
        if not endpoint and not receiving:
            return []
        if not reporting_token():
            raise ValueError("Missing reporting token")
        _cipher()
    except (KeyError, ValueError):
        log.warning("上报模块未启动：请检查 HTTPS 地址、上报令牌和加密密钥")
        return []
    if endpoint:
        return [asyncio.create_task(_worker("out", endpoint))]
    return [asyncio.create_task(_worker("in")) for _ in range(runtime.cfg.reporting.workers)]
