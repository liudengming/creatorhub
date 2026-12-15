"""Serialize the platform payload for a single account work."""

import json
from collections.abc import Mapping
from typing import Any


def serialize_work_snapshot(work: Mapping[str, Any]) -> str:
    """Keep malformed payloads from interrupting normalized work updates."""
    try:
        return json.dumps(dict(work), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return ""
