"""Project persisted works into the versioned account work webhook contract."""
from datetime import datetime
from importlib import import_module
import logging
import math
from typing import Any
from urllib.parse import urlsplit

from sqlmodel import Session, select

from app.event_center import ACCOUNT_WORK_UPSERTED, enqueue_data_event, has_webhook_subscribers
from app.models import AccountWork, DouyinAccount
from app.work_snapshots import channels_share_url, channels_nonce, read_work_snapshot


log = logging.getLogger("creatorhub.webhook")

_OUTBOUND_PLATFORMS = {
    "douyin": "DOUYIN",
    "kuaishou": "KUAISHOU",
    "xhs": "XIAOHONGSHU",
    "shipinhao": "WECHAT_CHANNELS",
}

_VIDEO_PARSERS = {
    "bilibili": ("bilibili", "parse_bili_aweme"),
    "douyin": ("douyin", "parse_aweme"),
    "facebook": ("facebook", "parse_facebook_aweme"),
    "instagram": ("instagram", "parse_ig_aweme"),
    "kuaishou": ("kuaishou", "parse_ks_feed"),
    "rednote": ("rednote", "parse_rednote_detail"),
    "shipinhao": ("channels", "parse_channels_feed"),
    "tiktok": ("tiktok", "parse_tiktok_aweme"),
    "twitter": ("twitter", "parse_twitter_aweme"),
    "xhs": ("xhs", "parse_note_detail"),
    "youtube": ("youtube", "parse_youtube_aweme"),
}


def _http_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    url = value.strip()
    if url.startswith("//"):
        url = "https:" + url
    try:
        parts = urlsplit(url)
        if (
            parts.scheme in {"http", "https"} and parts.hostname
            and parts.username is None and parts.password is None
        ):
            return url
    except ValueError:
        pass
    return None


def _video_url(row: AccountWork, snapshot: dict) -> str | None:
    parser_ref = _VIDEO_PARSERS.get(row.platform)
    if row.media_type != "video" or parser_ref is None or not snapshot:
        return None
    try:
        # Resolve only the platform being exported and avoid loading browser/engine packages at startup.
        platform, name = parser_ref
        parser = getattr(import_module(f"app.platforms.{platform}.extract"), name)
        if row.platform in {"xhs", "rednote"}:
            card = snapshot.get("note_card") or snapshot.get("noteCard") or snapshot
            work = parser(card, brief={"note_id": row.item_id, "type": "video"})
        else:
            work = parser(snapshot)
    except Exception:
        log.debug("提取作品 Webhook 视频地址失败 platform=%s item=%s", row.platform, row.item_id, exc_info=True)
        return None
    if work is not None:
        page_url = _http_url(work.source_url)
        for media in work.medias:
            if media.kind == "video" and not media.decode_key and not media.audio_url:
                url = _http_url(media.url)
                if url and url != page_url:
                    return url
    return None


def _webhook_duration(row: AccountWork, snapshot: dict) -> int | float | str | None:
    if row.media_type != "video":
        return None

    # Read the snapshot directly. Platform playback parsers may round or convert units.
    source = snapshot
    value = None
    if row.platform == "shipinhao":
        from app.platforms.channels.extract import channels_first_media

        media = channels_first_media(snapshot)
        seconds = media.get("videoPlayLen")
        if isinstance(seconds, (int, float, str)) and not isinstance(seconds, bool):
            try:
                milliseconds = float(seconds) * 1000
                if math.isfinite(milliseconds) and milliseconds >= 0:
                    return round(milliseconds)
            except (ValueError, OverflowError):
                pass
        value = media.get("durationMs")
        if value is None:
            value = media.get("duration")
    elif row.platform == "kuaishou":
        photo = snapshot.get("photo")
        if isinstance(photo, dict):
            value = photo.get("duration")
    else:
        if row.platform in {"xhs", "rednote"}:
            card = snapshot.get("note_card") or snapshot.get("noteCard")
            if isinstance(card, dict):
                source = card
            info = source.get("video_info") or source.get("videoInfo")
            if isinstance(info, dict):
                value = info.get("duration")
        video = source.get("video")
        if value is None and isinstance(video, dict):
            capa = video.get("capa")
            if isinstance(capa, dict):
                value = capa.get("duration")
            if value is None:
                value = video.get("duration")

    if value is None:
        value = source.get("duration")
    if value is None:
        fallback = {
            "xhs": "video_duration", "rednote": "video_duration",
            "instagram": "video_duration", "bilibili": "length",
            "youtube": "lengthSeconds", "shipinhao": "durationMs",
        }.get(row.platform)
        if fallback:
            value = source.get(fallback)
    if type(value) is int or (isinstance(value, float) and math.isfinite(value)):
        return value
    if isinstance(value, str) and value.strip():
        return value
    return None


def _account_work_data(row: AccountWork) -> dict[str, Any]:
    snapshot = read_work_snapshot(row.raw_json)
    item_id = row.item_id
    if row.platform == "shipinhao":
        item_id = channels_nonce(snapshot) or item_id
    return {
        "platform": row.platform,
        "account_id": row.account_id,
        "item_id": item_id,
        "desc": row.desc,
        "media_type": row.media_type,
        "publish_time": row.create_time or None,
        "status": row.status,
        "play_count": row.play_count,
        "like_count": row.like_count,
        "comment_count": row.comment_count,
        "collect_count": row.collect_count,
        "share_count": row.share_count,
        "cover_url": _http_url(row.cover_url),
        "video_url": _video_url(row, snapshot),
        "duration": _webhook_duration(row, snapshot),
        "share_url": (channels_share_url(snapshot) or None) if row.platform == "shipinhao" else None,
    }


def _account_work_author(session: Session, account_id: int, platform: str) -> dict[str, Any] | None:
    profile = session.exec(
        select(
            DouyinAccount.sec_uid, DouyinAccount.uid, DouyinAccount.douyin_id,
            DouyinAccount.nickname, DouyinAccount.avatar,
        ).where(DouyinAccount.id == account_id, DouyinAccount.platform == platform)
    ).one_or_none()
    if profile is None:
        return None
    sec_uid, uid, handle, nickname, avatar = profile
    return {
        "account_id": account_id,
        "platform": _OUTBOUND_PLATFORMS.get(platform, platform),
        "platform_user_id": sec_uid or uid or None,
        "handle": handle or None,
        "nickname": nickname or None,
        "avatar_url": _http_url(avatar),
    }


class AccountWorkEvents:
    def __init__(self, session: Session, observed_at: datetime):
        self.session = session
        self.observed_at = observed_at
        self.pending: list[tuple[str, dict[str, Any]]] = []
        self.enabled = False
        try:
            with session.no_autoflush:
                self.enabled = has_webhook_subscribers(session, ACCOUNT_WORK_UPSERTED)
        except Exception:
            log.exception("读取作品 Webhook 订阅失败，本次作品同步继续")

    def snapshot(self, row: AccountWork | None) -> dict[str, Any] | None:
        if not self.enabled or row is None:
            return None
        try:
            return _account_work_data(row)
        except Exception:
            log.exception("构造作品 Webhook 载荷失败 account=%s item=%s", row.account_id, row.item_id)
            return None

    def record_change(self, row: AccountWork, previous: dict[str, Any] | None, *, created: bool) -> None:
        if not created and previous is None:
            return
        current = self.snapshot(row)
        if current is not None and current != previous:
            self.pending.append(("created" if created else "updated", current))

    def flush(self) -> None:
        if not self.pending:
            return
        # Business write errors must still reach the caller. begin_nested()
        # also flushes pending changes, so flush the business rows before isolating the outbox.
        self.session.flush()
        try:
            with self.session.begin_nested():
                account = self.pending[0][1]
                author = _account_work_author(self.session, account["account_id"], account["platform"])
                for change, record in self.pending:
                    enqueue_data_event(
                        self.session, ACCOUNT_WORK_UPSERTED,
                        data_type="account_work",
                        aggregate_id=f"{record['platform']}:{record['account_id']}:{record['item_id']}",
                        operation="upsert",
                        change=change,
                        observed_at=self.observed_at,
                        record={
                            **record,
                            "platform": _OUTBOUND_PLATFORMS.get(record["platform"], record["platform"]),
                            "author": author,
                        },
                    )
        except Exception:
            log.exception("写入作品 Webhook 队列失败，已跳过本批 %s 条事件", len(self.pending))
        finally:
            self.pending.clear()
