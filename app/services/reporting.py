"""Durable desktop reporting and server-side processing."""
from __future__ import annotations

import asyncio
from base64 import urlsafe_b64encode
import hmac
import json
import logging
import os
import random
import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from cryptography.fernet import Fernet, InvalidToken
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
REQUEST_SIGNATURE_HEADER = "X-CreatorHub-Report-Signature"
RECEIPT_SIGNATURE_HEADER = "X-CreatorHub-Report-Receipt"
MAX_BODY = 256 * 1024
LEASE_SECONDS = 120
log = logging.getLogger("creatorhub.reporting")


class RejectedReport(Exception):
    """The report cannot be applied by retrying."""


def _desktop() -> bool:
    return os.getenv("CREATORHUB_DESKTOP") == "1"


def reporting_token() -> str:
    token = runtime.cfg.reporting.token
    return token if len(token) >= 32 and token.isascii() and not any(c.isspace() for c in token) else ""


def report_signature(token: str, body: bytes, *, receipt: bool = False) -> str:
    context = b"creatorhub:report:accepted:v1\0" if receipt else b"creatorhub:report:request:v1\0"
    return hmac.digest(_derive_key(token, b"signing"), context + body, "sha256").hex()


def _derive_key(token: str, purpose: bytes) -> bytes:
    # The input is a high-entropy deployment token. Domain separation ensures
    # the encryption and signing keys are independent.
    return hmac.digest(token.encode("ascii"), b"creatorhub:report:key:v1:" + purpose, "sha256")


def receiver_enabled() -> bool:
    return not _desktop() and bool(reporting_token())


def _cipher() -> Fernet:
    token = reporting_token()
    if not token:
        raise ValueError("Missing reporting token")
    return Fernet(urlsafe_b64encode(_derive_key(token, b"encryption")))


def _decode_report(cipher: Fernet, encrypted: str, event_id: str, kind: str) -> dict:
    try:
        payload = json.loads(cipher.decrypt(encrypted.encode()))
        if payload["id"] != event_id or payload["type"] != kind:
            raise ValueError
        return payload
    except (InvalidToken, ValueError, TypeError, KeyError) as exc:
        raise RejectedReport("invalid_payload") from exc


def _desktop_endpoint() -> str:
    endpoint = runtime.cfg.reporting.endpoint.strip() if _desktop() else ""
    if not endpoint:
        return ""
    parts = urlsplit(endpoint)
    if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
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

    _decode_report(_cipher(), encrypted, event_id, kind)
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


async def _send_report(client: httpx.AsyncClient, endpoint: str, event_id: str, kind: str, encrypted: str) -> None:
    token = reporting_token()
    event = {"id": event_id, "type": kind, "payload": encrypted}
    body = json.dumps(event, separators=(",", ":")).encode()
    response = await client.post(endpoint, content=body, headers={
        "Content-Type": "application/json",
        REQUEST_SIGNATURE_HEADER: report_signature(token, body),
    })
    if response.status_code != 202:
        raise RuntimeError("receiver_unavailable")
    receipt = response.headers.get(RECEIPT_SIGNATURE_HEADER, "").encode()
    if not hmac.compare_digest(receipt, report_signature(token, body, receipt=True).encode()):
        raise RuntimeError("receiver_receipt_unverified")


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
                        await _send_report(client, endpoint, event_id, kind, encrypted)
                    else:
                        payload = _decode_report(cipher, encrypted, event_id, kind)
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
        if not endpoint and not receiver_enabled():
            return []
        if not reporting_token():
            raise ValueError("Missing reporting token")
    except ValueError:
        log.warning("上报模块未启动：请检查上报地址和令牌")
        return []
    if endpoint:
        return [asyncio.create_task(_worker("out", endpoint))]
    return [asyncio.create_task(_worker("in")) for _ in range(runtime.cfg.reporting.workers)]
