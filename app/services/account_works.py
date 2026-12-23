"""Apply normalized work updates inside the caller's SQLite transaction."""
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import false, update
from sqlmodel import Session, select

from app.services.account_work_events import AccountWorkEvents
from app.models import AccountWork
from app.work_snapshots import (
    DOUYIN_CREATOR_ANALYTICS,
    channels_share_url, channels_nonce, channels_object_id,
    douyin_creator_analytics,
    read_work_snapshot,
    serialize_work_snapshot,
    set_channels_share_url,
)


_WORK_FIELDS = AccountWork.model_fields.keys() - {
    "id", "platform", "account_id", "item_id", "created_at", "fetched_at",
}


class AccountWorkWriter:
    def __init__(self, session: Session, account_id: int, platform: str, fetched_at: datetime):
        self.session = session
        self.account_id = account_id
        self.platform = platform
        self.fetched_at = fetched_at
        # Reserve SQLite's write lock before the lookup. Existing databases can
        # contain duplicate items, so introducing a unique index here would
        # require migrating references to those rows.
        session.exec(update(AccountWork).where(false()).values(fetched_at=fetched_at))
        self.events = AccountWorkEvents(session, fetched_at)
        self.rows = {}
        self.by_object_id = {}
        for row in session.exec(select(AccountWork).where(
                AccountWork.account_id == account_id).order_by(AccountWork.id)):
            self.rows.setdefault(row.item_id, row)
            if platform == "shipinhao":
                oid = channels_object_id(read_work_snapshot(row.raw_json), row.item_id)
                self.by_object_id.setdefault(oid, row)

    def upsert(self, item: Mapping[str, Any], *, media_type_on_insert: str = "video") -> tuple[AccountWork, bool]:
        item_id = item["item_id"]
        if self.platform == "shipinhao":
            snapshot = read_work_snapshot(item.get("raw_json") or "")
            oid = channels_object_id(snapshot, item_id)
            nonce = channels_nonce(snapshot)
            row = self.by_object_id.get(oid) or self.rows.get(nonce or item_id)
            item_id = nonce or (row.item_id if row else item_id)
        else:
            row = self.rows.get(item_id)
        created = row is None
        previous_data = self.events.snapshot(row)
        if created:
            row = AccountWork(platform=self.platform, account_id=self.account_id, item_id=item_id,
                              media_type=media_type_on_insert)
            self.rows[item_id] = row
        if self.platform == "shipinhao":
            self.by_object_id[oid] = row
            if row.item_id != item_id and item_id not in self.rows:
                self.rows.pop(row.item_id, None)
                row.item_id = item_id
                self.rows[item_id] = row
        for key, value in item.items():
            if key in _WORK_FIELDS and value is not None and (key != "raw_json" or value):
                if key == "raw_json" and self.platform == "shipinhao" and not created:
                    previous_link = channels_share_url(read_work_snapshot(row.raw_json))
                    if previous_link:
                        snapshot = read_work_snapshot(value)
                        if not snapshot:
                            continue
                        set_channels_share_url(snapshot, channels_share_url(snapshot) or previous_link)
                        value = serialize_work_snapshot(snapshot) or row.raw_json
                if key == "raw_json" and self.platform == "douyin" and not created:
                    previous_analytics = douyin_creator_analytics(read_work_snapshot(row.raw_json))
                    if previous_analytics:
                        snapshot = read_work_snapshot(value)
                        if not snapshot:
                            continue
                        snapshot[DOUYIN_CREATOR_ANALYTICS] = {
                            **previous_analytics, **douyin_creator_analytics(snapshot),
                        }
                        value = serialize_work_snapshot(snapshot) or row.raw_json
                setattr(row, key, value)
        row.fetched_at = self.fetched_at
        self.session.add(row)
        self.events.record_change(row, previous_data, created=created)
        return row, created

    def flush_events(self) -> None:
        self.events.flush()
