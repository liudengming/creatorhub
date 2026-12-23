"""Persistent webhook outbox with signed, concurrent, retryable delivery."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from fnmatch import fnmatchcase
import hashlib
import hmac
import json
import logging
import re
import time
from typing import Any
from urllib.parse import urlsplit, parse_qsl
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import delete
from sqlmodel import Session, select

from .db import get_session
from .models import WebhookDelivery, WebhookEvent, WebhookSubscription

MASK = "********"
MAX_WEBHOOK_EVENTS = 500
ACCOUNT_WORK_UPSERTED = "data.account_work.upserted"
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_RESERVED_HEADERS = {
    "host",
    "content-type",
    "content-length",
    "transfer-encoding",
    "connection",
    "accept-encoding",
}

WEBHOOK_EVENTS: tuple[dict[str, str], ...] = (
    {"key": "account.operation", "label": "账号执行日志", "group": "账号与风控", "desc": "账号操作记录、执行状态与风控信号"},
    {"key": "account.invalid", "label": "账号登录失效", "group": "账号与风控", "desc": "检测到账号登录态失效时触发"},
    {"key": "publish.completed", "label": "发布成功 / 存草稿", "group": "发布与作品", "desc": "作品发布完成或保存至平台草稿箱"},
    {"key": "publish.failed", "label": "发布失败 / 待核对", "group": "发布与作品", "desc": "发布失败或结果需人工核对"},
    {"key": "work.health_alert", "label": "作品异常 / 0播告警", "group": "发布与作品", "desc": "作品状态异常、违规或持续 0 播告警"},
    {"key": ACCOUNT_WORK_UPSERTED, "label": "绑定账号作品同步", "group": "数据同步", "desc": "绑定账号作品新增或对外字段变化，需要显式订阅"},
    {"key": "work.growth_alert", "label": "作品增长预警", "group": "发布与作品", "desc": "作品播放量/点赞量达到设定阈值或出现增长激增"},
    {"key": "monitor.new_work", "label": "主页监控新作品", "group": "监控采集", "desc": "监控创作者主页发现新发布作品"},
    {"key": "monitor.new_comment", "label": "评论监控新评论", "group": "监控采集", "desc": "评论监控捕获到新评论"},
    {"key": "monitor.new_danmaku", "label": "弹幕监控新弹幕", "group": "监控采集", "desc": "弹幕监控捕获到新弹幕"},
    {"key": "group.members.changed", "label": "群成员变化", "group": "社群与直播", "desc": "群组快照检测到成员新增或退出"},
    {"key": "live.lead.created", "label": "新增直播线索", "group": "社群与直播", "desc": "直播间线索库新增意向线索"},
    {"key": "live.lead.updated", "label": "直播线索更新", "group": "社群与直播", "desc": "直播线索跟进状态发生变化"},
)

WEBHOOK_EVENT_LABELS: dict[str, str] = {
    **{item["key"]: item["label"] for item in WEBHOOK_EVENTS},
    "webhook.test": "连通性测试",
}


def parse_headers(raw: str | dict | None) -> dict[str, str]:
    if isinstance(raw, dict):
        data = raw
    else:
        try:
            data = json.loads(raw or "{}")
        except (TypeError, ValueError):
            return {}
    if not isinstance(data, dict):
        return {}
    result: dict[str, str] = {}
    for k, v in data.items():
        key = str(k or "").strip()
        val = str(v if v is not None else "").strip()
        if key and val:
            result[key] = val
    return result


def redact_headers(headers: dict[str, str]) -> dict[str, str]:
    return {k: MASK for k, v in headers.items() if k and v}


def merge_and_validate_headers(old: dict[str, str], submitted: dict[str, Any] | None) -> dict[str, str]:
    if submitted is None:
        return dict(old)
    if not isinstance(submitted, dict):
        raise HTTPException(422, "自定义请求头必须是 JSON 对象")
    if len(submitted) > 12:
        raise HTTPException(422, "自定义请求头最多配置 12 项")
    merged: dict[str, str] = {}
    old_by_lower = {k.lower(): (k, v) for k, v in old.items()}
    for raw_k, raw_v in submitted.items():
        key = str(raw_k or "").strip()
        if not key:
            continue
        low = key.lower()
        if low in _RESERVED_HEADERS or low.startswith("x-creatorhub-"):
            raise HTTPException(422, f"请求头「{key}」为系统保留字段，不允许覆盖")
        if not _HEADER_NAME_RE.match(key):
            raise HTTPException(422, f"请求头名称「{key}」包含非法字符")
        val = str(raw_v if raw_v is not None else "").strip()
        if "\r" in val or "\n" in val or len(val) > 1000:
            raise HTTPException(422, f"请求头「{key}」的值格式无效或过长")
        if val == MASK:
            if low in old_by_lower:
                merged[key] = old_by_lower[low][1]
            else:
                raise HTTPException(422, f"请求头「{key}」尚未配置，请填写真实值")
        elif val:
            merged[key] = val
    return merged


def normalize_timeout(value: Any, default: int = 10) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return default
    return max(3, min(num, 30))


def _subscribed_patterns(raw_event_types: str | list | None) -> list[str]:
    if isinstance(raw_event_types, list):
        values = raw_event_types
    else:
        try:
            values = json.loads(raw_event_types or "[]")
        except (TypeError, ValueError):
            values = []
    if not isinstance(values, list):
        return []
    return [str(v or "").strip() for v in values if str(v or "").strip()]


def _subscribed(subscription: WebhookSubscription, event_type: str) -> bool:
    patterns = _subscribed_patterns(subscription.event_types)
    if not patterns:
        return False
    et = (event_type or "").strip()
    # Data integrations opt in to each dataset. Existing alert subscriptions may use "*".
    if et.startswith("data."):
        return et in patterns
    for pat in patterns:
        if pat == "*" or pat == et:
            return True
        if ("*" in pat or "?" in pat) and fnmatchcase(et, pat):
            return True
    return False


def _redact_webhook_text(text: str, secret: str, headers: dict[str, str]) -> str:
    result = str(text or "")
    hidden = [secret] if secret else []
    hidden.extend(v for v in headers.values() if v and len(v) >= 4)
    for token in sorted(set(hidden), key=len, reverse=True):
        result = result.replace(token, MASK)
    return result[:600]


def delete_webhook_history(session: Session, ids: list[int]) -> None:
    for offset in range(0, len(ids), 500):
        batch = ids[offset:offset + 500]
        session.execute(delete(WebhookDelivery).where(WebhookDelivery.event_id.in_(batch)))
        session.execute(delete(WebhookEvent).where(WebhookEvent.id.in_(batch)))


def _destination(url: str) -> str:
    # Paths and query strings often contain receiver tokens.
    try:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc.rsplit('@', 1)[-1]}"
    except ValueError:
        return ""


def _prune_old_events(session: Session, *, data_events: bool = False) -> None:
    is_data_event = WebhookEvent.event_type.startswith("data.")
    overflow = session.exec(
        select(WebhookEvent.id)
        .where(WebhookEvent.status.in_(["delivered", "skipped"]))
        .where(is_data_event if data_events else ~is_data_event)
        .order_by(WebhookEvent.id.desc())
        .offset(MAX_WEBHOOK_EVENTS)
        .limit(100)
    ).all()
    if overflow:
        delete_webhook_history(session, list(overflow))
        session.commit()


def has_webhook_subscribers(session: Session, event_type: str) -> bool:
    enabled = session.exec(
        select(WebhookSubscription).where(WebhookSubscription.enabled == True)  # noqa: E712
    )
    return any(_subscribed(sub, event_type) for sub in enabled)


def enqueue_event(
    session: Session,
    event_type: str,
    payload: dict,
    *,
    aggregate_type: str = "",
    aggregate_id: str = "",
) -> WebhookEvent:
    """Append a webhook event to the caller's transaction."""
    event = WebhookEvent(
        event_type=event_type,
        aggregate_type=str(aggregate_type or "").strip(),
        aggregate_id=str(aggregate_id or "").strip(),
        payload_json=json.dumps(payload or {}, ensure_ascii=False, separators=(",", ":")),
    )
    session.add(event)
    return event


def enqueue_data_event(
    session: Session,
    event_type: str,
    *,
    data_type: str,
    aggregate_id: str,
    operation: str,
    change: str,
    observed_at: datetime,
    record: dict,
    schema_version: int = 1,
) -> WebhookEvent:
    """Publish a versioned data record without committing the business transaction."""
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=timezone.utc)
    return enqueue_event(
        session, event_type,
        {
            "schema_version": schema_version,
            "event_id": str(uuid4()),
            "data_type": data_type,
            "operation": operation,
            "change": change,
            "observed_at": observed_at.astimezone(timezone.utc).isoformat(),
            "record": record,
        },
        aggregate_type=data_type,
        aggregate_id=aggregate_id,
    )


def emit_event(
    event_type: str,
    payload: dict,
    *,
    aggregate_type: str = "",
    aggregate_id: str = "",
    only_if_subscribed: bool = False,
) -> int:
    clean_type = str(event_type or "").strip()
    if not clean_type:
        return 0
    with get_session() as session:
        if only_if_subscribed and not has_webhook_subscribers(session, clean_type):
            return 0
        event = enqueue_event(
            session, clean_type, payload, aggregate_type=aggregate_type, aggregate_id=aggregate_id,
        )
        session.commit()
        session.refresh(event)
        event_id = int(event.id)
        _prune_old_events(session)
        return event_id


async def send_webhook_request(
    *,
    url: str,
    secret: str = "",
    custom_headers: dict[str, str] | None = None,
    verify_ssl: bool = True,
    timeout_seconds: int = 10,
    envelope: dict[str, Any],
) -> dict[str, Any]:
    import httpx

    headers_map = dict(custom_headers or {})
    body = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    signature = hmac.new(
        (secret or "").encode("utf-8"),
        body,
        hashlib.sha256,
    ).hexdigest()
    timestamp = str(int(time.time()))
    req_headers = {
        **headers_map,
        "content-type": "application/json; charset=utf-8",
        "user-agent": "CreatorHub-Webhook/1.0",
        "x-creatorhub-event": str(envelope.get("type") or ""),
        "x-creatorhub-delivery": str(envelope.get("id") or ""),
        "x-creatorhub-timestamp": timestamp,
        "x-creatorhub-signature-256": "sha256=" + signature,
    }

    def safe_preview(text: str) -> str:
        text = text.replace(url, _destination(url)).replace(signature, MASK)
        try:
            parts = urlsplit(url)
        except ValueError:
            return "无效的 Webhook 地址"
        tokens = [v for _, v in parse_qsl(parts.query) if v]
        tokens.extend(v for v in headers_map.values() if v)
        tokens.extend(part for part in parts.path.split("/") if len(part) >= 12)
        for value in sorted(set(tokens), key=len, reverse=True):
            text = text.replace(value, MASK)
        return _redact_webhook_text(text, secret, headers_map)

    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(
            timeout=float(normalize_timeout(timeout_seconds)),
            verify=verify_ssl,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            response = await client.post(url, content=body, headers=req_headers)
        latency_ms = max(1, int((time.perf_counter() - started) * 1000))
        preview = safe_preview(response.text.strip())[:240]
        if 200 <= response.status_code < 300:
            return {
                "ok": True,
                "status_code": response.status_code,
                "latency_ms": latency_ms,
                "error": "",
                "response_preview": preview,
            }
        return {
            "ok": False,
            "status_code": response.status_code,
            "latency_ms": latency_ms,
            "error": _redact_webhook_text(
                f"HTTP {response.status_code}" + (f" {preview}" if preview else ""),
                secret,
                headers_map,
            ),
            "response_preview": preview,
        }
    except Exception as exc:
        latency_ms = max(1, int((time.perf_counter() - started) * 1000))
        return {
            "ok": False,
            "status_code": 0,
            "latency_ms": latency_ms,
            "error": safe_preview(f"{type(exc).__name__}: {exc}"),
            "response_preview": "",
        }


async def test_webhook_subscription(
    *,
    url: str,
    secret: str = "",
    custom_headers: dict[str, str] | None = None,
    verify_ssl: bool = True,
    timeout_seconds: int = 10,
    subscription_id: int | None = None,
    subscription_name: str = "",
    persist_health: bool = False,
) -> dict[str, Any]:
    now_iso = datetime.utcnow().isoformat() + "Z"
    envelope = {
        "id": 0,
        "type": "webhook.test",
        "aggregate_type": "webhook",
        "aggregate_id": str(subscription_id or "draft"),
        "created_at": now_iso,
        "data": {
            "message": "CreatorHub Webhook 连通性测试消息，收到且验签通过即配置正常 ✓",
            "subscription_name": subscription_name or "Webhook",
            "signed": bool(secret),
        },
    }
    res = await send_webhook_request(
        url=url,
        secret=secret,
        custom_headers=custom_headers,
        verify_ssl=verify_ssl,
        timeout_seconds=timeout_seconds,
        envelope=envelope,
    )
    if persist_health and subscription_id is not None:
        now = datetime.utcnow()
        with get_session() as session:
            sub = session.get(WebhookSubscription, subscription_id)
            if sub is not None:
                sub.last_status = "ok" if res["ok"] else "failed"
                sub.last_status_code = int(res["status_code"] or 0)
                sub.last_error = "" if res["ok"] else str(res["error"] or "")[:300]
                sub.last_sent_at = now
                session.add(sub)
                session.commit()
    return res


async def dispatch_event(event_id: int) -> dict:
    with get_session() as session:
        event = session.get(WebhookEvent, event_id)
        if event is None:
            return {"ok": False, "error": "事件不存在"}
        matched = [
            {
                "id": row.id,
                "name": row.name or f"Webhook #{row.id}",
                "url": row.url,
                "secret": row.secret or "",
                "headers": parse_headers(row.headers_json),
                "verify_ssl": row.verify_ssl is not False,
                "timeout_seconds": normalize_timeout(row.timeout_seconds),
            }
            for row in session.exec(
                select(WebhookSubscription).where(WebhookSubscription.enabled == True)  # noqa: E712
            ).all()
            if _subscribed(row, event.event_type)
        ]
        try:
            payload = json.loads(event.payload_json or "{}")
        except (TypeError, ValueError):
            payload = {}
        envelope = {
            "id": event.id,
            "type": event.event_type,
            "aggregate_type": event.aggregate_type,
            "aggregate_id": event.aggregate_id,
            "created_at": event.created_at.isoformat() + "Z",
            "data": payload,
        }

    if not matched:
        with get_session() as session:
            event = session.get(WebhookEvent, event_id)
            if event is None:
                return {"ok": False, "error": "事件已被删除"}
            event.attempts += 1
            event.delivered_count = 0
            event.last_error = ""
            event.status = "skipped"
            session.add(event)
            session.commit()
        return {
            "ok": True,
            "skipped": True,
            "event_id": event_id,
            "status": "skipped",
            "subscriptions": 0,
            "delivered": 0,
            "errors": [],
        }

    async def _send_to(sub: dict) -> tuple[dict, dict]:
        sub["sent_at"] = datetime.utcnow()
        res = await send_webhook_request(
            url=sub["url"],
            secret=sub["secret"],
            custom_headers=sub["headers"],
            verify_ssl=sub["verify_ssl"],
            timeout_seconds=sub["timeout_seconds"],
            envelope=envelope,
        )
        return sub, res

    outcomes = await asyncio.gather(*(_send_to(sub) for sub in matched))
    delivered = 0
    errors: list[str] = []
    now = datetime.utcnow()

    with get_session() as session:
        event = session.get(WebhookEvent, event_id)
        if event is None or event.created_at.isoformat() + "Z" != envelope["created_at"]:
            return {"ok": False, "error": "事件已被删除"}
        event.attempts += 1
        deliveries = []
        for sub, res in outcomes:
            deliveries.append(WebhookDelivery(
                event_id=event_id, subscription_id=sub["id"], subscription_name=sub["name"],
                destination=_destination(sub["url"]), attempt=event.attempts, sent_at=sub["sent_at"],
                ok=res["ok"], status_code=res.get("status_code") or 0,
                latency_ms=res.get("latency_ms") or 0, error=res.get("error", "")[:600],
                response_preview=res.get("response_preview", "")[:240],
            ))
            if res["ok"]:
                delivered += 1
            else:
                errors.append(f"{sub['name']}: {res['error']}")
            row = session.get(WebhookSubscription, sub["id"])
            if row is not None:
                row.last_status = "ok" if res["ok"] else "failed"
                row.last_status_code = int(res["status_code"] or 0)
                row.last_error = "" if res["ok"] else str(res["error"] or "")[:300]
                row.last_sent_at = now
                session.add(row)

        event.delivered_count = delivered
        event.last_error = "\n".join(errors)[-2000:]
        if delivered == len(matched):
            event.status = "delivered"
            event.delivered_at = now
        elif delivered:
            event.status = "partial"
        else:
            event.status = "failed"
        session.add(event)
        # A history failure must not cause a successful callback to be sent again.
        session.flush()
        try:
            with session.begin_nested():
                session.add_all(deliveries)
        except Exception:
            logging.getLogger(__name__).exception("Webhook 投递明细写入失败 event_id=%s", event_id)
        session.commit()
        return {
            "ok": not errors,
            "event_id": event.id,
            "status": event.status,
            "subscriptions": len(matched),
            "delivered": delivered,
            "errors": errors,
        }


async def dispatch_pending(limit: int = 20, *, data_events: bool | None = None) -> list[dict]:
    stmt = (
        select(WebhookEvent.id)
        .where(WebhookEvent.status.in_(["pending", "partial", "failed"]))
        .where(WebhookEvent.attempts < 5)
    )
    if data_events is not None:
        is_data_event = WebhookEvent.event_type.startswith("data.")
        stmt = stmt.where(is_data_event if data_events else ~is_data_event)
    with get_session() as session:
        ids = list(session.exec(
            stmt.order_by(WebhookEvent.created_at, WebhookEvent.id)
            .limit(max(1, min(int(limit or 20), 100)))
        ).all())
    results = [await dispatch_event(int(event_id)) for event_id in ids]
    if results and data_events is not False:
        with get_session() as session:
            _prune_old_events(session, data_events=True)
    return results
