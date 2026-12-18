"""Authenticated desktop ingestion endpoint."""
from __future__ import annotations

import hmac
import json
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from app.services import reporting

router = APIRouter()


@router.post(reporting.INGEST_PATH, status_code=202, include_in_schema=False)
async def ingest_event(request: Request):
    if not reporting.receiver_enabled():
        raise HTTPException(404)
    token = reporting.reporting_token()
    authorization = request.headers.get("authorization", "").encode()
    if not token or not hmac.compare_digest(authorization, f"Bearer {token}".encode()):
        raise HTTPException(401)
    if not reporting.receiver_configured():
        raise HTTPException(503, "上报接收服务的加密配置不可用")

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > reporting.MAX_BODY:
            raise HTTPException(413)
        body.extend(chunk)
    try:
        event = json.loads(body)
        event_id = event["id"]
        kind = event["type"]
        encrypted = event["payload"]
        if (not isinstance(event_id, str) or str(UUID(event_id)) != event_id
                or not isinstance(kind, str) or kind not in reporting.HANDLERS
                or type(event["version"]) is not int or event["version"] != 1
                or not isinstance(encrypted, str) or not encrypted.isascii() or not encrypted):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise HTTPException(422, "无效的上报事件") from None
    await run_in_threadpool(reporting.accept_report, event_id, kind, encrypted)
    return {"id": event_id, "status": "accepted"}
