"""Authenticated desktop ingestion endpoint."""
from __future__ import annotations

import hmac
import json
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from app.services import reporting

router = APIRouter()


@router.post(reporting.INGEST_PATH, status_code=202, include_in_schema=False)
async def ingest_event(request: Request, response: Response):
    if not reporting.receiver_enabled():
        raise HTTPException(404)
    token = reporting.reporting_token()
    signature = request.headers.get(reporting.REQUEST_SIGNATURE_HEADER, "").encode()
    if not token or len(signature) != 64:
        raise HTTPException(401)

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > reporting.MAX_BODY:
            raise HTTPException(413)
        body.extend(chunk)
    if not hmac.compare_digest(signature, reporting.report_signature(token, body).encode()):
        raise HTTPException(401)
    try:
        event = json.loads(body)
        if not isinstance(event, dict) or event.keys() != {"id", "type", "payload"}:
            raise ValueError
        event_id, kind, encrypted = event["id"], event["type"], event["payload"]
        if (not isinstance(event_id, str) or str(UUID(event_id)) != event_id
                or not isinstance(kind, str) or kind not in reporting.HANDLERS
                or not isinstance(encrypted, str) or not encrypted.isascii() or not encrypted):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise HTTPException(422, "无效的上报事件") from None
    try:
        await run_in_threadpool(reporting.accept_report, event_id, kind, encrypted)
    except reporting.RejectedReport:
        raise HTTPException(422, "无法验证上报密文") from None
    response.headers[reporting.RECEIPT_SIGNATURE_HEADER] = reporting.report_signature(token, body, receipt=True)
    return {"id": event_id, "status": "accepted"}
