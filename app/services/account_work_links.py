"""Platform share URLs for account work events."""
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from app.models import AccountWork
from app.work_snapshots import channels_share_url


def _douyin(row: AccountWork, snapshot: dict) -> str | None:
    path = {"video": "video", "images": "note"}.get(row.media_type)
    if not path or not row.item_id:
        return None
    return f"https://www.douyin.com/{path}/{quote(row.item_id, safe='')}"


def _kuaishou(row: AccountWork, snapshot: dict) -> str | None:
    if not row.item_id:
        return None
    return f"https://www.kuaishou.com/short-video/{quote(row.item_id, safe='')}"


def _xhs(row: AccountWork, snapshot: dict) -> str | None:
    from app.services.link_convert import build_xhs_note_url

    card = snapshot.get("note_card")
    card = card if isinstance(card, dict) else {}
    token = (snapshot.get("xsec_token") or snapshot.get("xsecToken")
             or card.get("xsec_token") or card.get("xsecToken") or row.xsec_token)
    source = (snapshot.get("xsec_source") or snapshot.get("xsecSource")
              or card.get("xsec_source") or card.get("xsecSource") or "")
    return build_xhs_note_url(row.item_id, token, source) or None


def _channels(row: AccountWork, snapshot: dict) -> str | None:
    return channels_share_url(snapshot) or None


_BUILDERS: dict[str, Callable[[AccountWork, dict[str, Any]], str | None]] = {
    "douyin": _douyin,
    "kuaishou": _kuaishou,
    "xhs": _xhs,
    "shipinhao": _channels,
}


def build_share_url(row: AccountWork, snapshot: dict[str, Any]) -> str | None:
    builder = _BUILDERS.get(row.platform)
    return builder(row, snapshot) if builder else None
