"""Serialize the platform payload for a single account work."""

import json
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

DOUYIN_CREATOR_ANALYTICS = "creator_analytics"


def douyin_creator_analytics(work: Mapping[str, Any]) -> dict:
    analytics = work.get(DOUYIN_CREATOR_ANALYTICS)
    return analytics if isinstance(analytics, dict) else {}


def douyin_work_is_private(snapshot: str) -> bool:
    status = read_work_snapshot(snapshot).get("status")
    return isinstance(status, dict) and status.get("private_status") in (1, "1")


def channels_nonce(work: dict) -> str:
    value = work.get("objectNonce")
    return str(value).strip() if type(value) in (str, int) else ""


def channels_object_id(work: dict, fallback: str) -> str:
    """The creator API uses objectId even when AccountWork stores objectNonce."""
    for key in ("objectId", "exportId", "id"):
        value = str(work.get(key) or "").strip()
        if value and value != "0":
            return value
    return fallback


def channels_share_url(work: Mapping[str, Any]) -> str:
    link = normalize_channels_share_url(work.get("share_url"))
    if link:
        return link
    # Read snapshots written before share_url moved to the top level.
    metadata = work.get("_creatorhub")
    if not isinstance(metadata, Mapping):
        return ""
    return normalize_channels_share_url(metadata.get("share_url"))


def normalize_channels_share_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    value = value.strip()
    try:
        url = urlsplit(value)
    except ValueError:
        return ""
    if url.scheme == "https" and url.netloc in {"weixin.qq.com", "channels.weixin.qq.com"} and url.path:
        return value
    return ""


def read_work_snapshot(snapshot: str) -> dict:
    try:
        work = json.loads(snapshot)
    except (ValueError, TypeError, RecursionError):
        return {}
    return work if isinstance(work, dict) else {}


def set_channels_share_url(work: dict, link: str) -> None:
    work["share_url"] = link
    metadata = work.get("_creatorhub")
    if isinstance(metadata, dict) and "share_url" in metadata:
        remaining = {key: value for key, value in metadata.items() if key != "share_url"}
        if remaining:
            work["_creatorhub"] = remaining
        else:
            work.pop("_creatorhub")


def serialize_work_snapshot(work: Mapping[str, Any]) -> str:
    """Keep malformed payloads from interrupting normalized work updates."""
    try:
        return json.dumps(dict(work), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return ""
