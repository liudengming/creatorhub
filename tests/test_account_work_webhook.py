import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

from sqlmodel import Session, SQLModel, create_engine, select, text

from app.event_center import ACCOUNT_WORK_UPSERTED, dispatch_event, dispatch_pending, enqueue_event
from app.models import AccountWork, DouyinAccount, WebhookEvent, WebhookSubscription
from app.services.account_work_events import _account_work_data
from app.services.account_works import AccountWorkWriter


class AccountWorkWebhookTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = create_engine("sqlite://")
        self.addCleanup(self.db.dispose)
        SQLModel.metadata.create_all(self.db)
        self.now = datetime(2026, 12, 17, 12)
        self.item = {
            "item_id": "123", "play_count": 0, "desc": "作品",
            "raw_json": '{"share_url":"https://weixin.qq.com/sph/example","secret":"private"}',
            "xsec_token": "private",
        }

    def subscribe(self, pattern, name="receiver"):
        with Session(self.db) as session:
            session.add(WebhookSubscription(
                name=name, event_types=json.dumps([pattern]), url=f"https://example.com/{name}",
            ))
            session.commit()

    def test_xhs_share_url(self):
        base = "https://www.xiaohongshu.com/explore/abc"
        for media, raw, stored, suffix in [
            ("video", {"xsec_token": "a+b=", "xsec_source": "pc_creatormng"}, "old",
             "?xsec_token=a%2Bb%3D&xsec_source=pc_creatormng"),
            ("images", {"note_card": {"xsecToken": "abc", "xsecSource": "app_share"}}, "",
             "?xsec_token=abc&xsec_source=app_share"),
            ("images", {}, "stored", "?xsec_token=stored"),
            ("video", {"xsec_source": "app_share"}, "", ""),
        ]:
            with self.subTest(media=media, suffix=suffix):
                row = AccountWork(platform="xhs", account_id=1, item_id="abc", media_type=media,
                                  raw_json=json.dumps(raw), xsec_token=stored)
                self.assertEqual(_account_work_data(row)["share_url"], base + suffix)

    def test_douyin_video_share_url_uses_work_id(self):
        row = AccountWork(platform="douyin", account_id=1, item_id="7722049168763555091",
                          media_type="video", raw_json='{"share_url":"https://www.iesdouyin.com/share/video/7722049168763555091/?did=test"}')
        expected = "https://www.douyin.com/video/7722049168763555091"
        self.assertEqual(_account_work_data(row)["share_url"], expected)
        row.raw_json = "{}"
        self.assertEqual(_account_work_data(row)["share_url"], expected)
        row.media_type = "images"
        self.assertEqual(_account_work_data(row)["share_url"], "https://www.douyin.com/note/7722049168763555091")

    def test_kuaishou_share_urls_and_fallbacks(self):
        for media in ("images", "video"):
            row = AccountWork(platform="kuaishou", account_id=1, item_id="3xabc", media_type=media)
            self.assertEqual(_account_work_data(row)["share_url"], "https://www.kuaishou.com/short-video/3xabc")
            row.item_id = ""
            self.assertIsNone(_account_work_data(row)["share_url"])
        row = AccountWork(platform="unknown", account_id=1, item_id="123")
        self.assertIsNone(_account_work_data(row)["share_url"])

    def test_all_events_preserves_explicit_data_subscription(self):
        from app.api.notifications import _normalize_webhook_events
        from app.event_center import _subscribed

        for events in (["*", ACCOUNT_WORK_UPSERTED], [ACCOUNT_WORK_UPSERTED, "*"]):
            saved = _normalize_webhook_events(events)
            sub = WebhookSubscription(event_types=json.dumps(saved))
            self.assertTrue(_subscribed(sub, ACCOUNT_WORK_UPSERTED))
            self.assertTrue(_subscribed(sub, "publish.failed"))
            self.assertFalse(_subscribed(sub, "data.other"))

    def test_wildcard_and_rollback_do_not_create_events(self):
        self.subscribe("*")
        self.subscribe("data.*", name="wildcard")
        with Session(self.db) as session:
            writer = AccountWorkWriter(session, 1, "shipinhao", self.now)
            writer.upsert(self.item)
            writer.flush_events()
            session.commit()
            self.assertEqual(session.exec(select(WebhookEvent)).all(), [])

        self.subscribe(ACCOUNT_WORK_UPSERTED)
        with Session(self.db) as session:
            writer = AccountWorkWriter(session, 1, "shipinhao", self.now)
            writer.upsert({**self.item, "item_id": "rollback"})
            writer.flush_events()
            session.flush()
            self.assertEqual(len(session.exec(select(WebhookEvent)).all()), 1)
            session.rollback()
        with Session(self.db) as session:
            self.assertEqual(session.exec(select(WebhookEvent)).all(), [])
            self.assertEqual([row.item_id for row in session.exec(select(AccountWork))], ["123"])

    def test_channels_nonce_is_stored_and_used_for_record_and_aggregate(self):
        self.subscribe(ACCOUNT_WORK_UPSERTED)
        with Session(self.db) as session:
            for nonce in ("000987", "000987", "000988"):
                writer = AccountWorkWriter(session, 1, "shipinhao", self.now)
                writer.upsert({"item_id": "123", "raw_json": json.dumps({"objectId": "export/abc", "objectNonce": nonce})})
                writer.flush_events()
                session.commit()
            self.assertEqual(session.exec(select(AccountWork)).one().item_id, "000988")
            events = session.exec(select(WebhookEvent).order_by(WebhookEvent.id)).all()
            self.assertEqual([json.loads(e.payload_json)["record"]["item_id"] for e in events],
                             ["000987", "000988"])
            self.assertEqual([e.aggregate_id for e in events], ["shipinhao:1:000987", "shipinhao:1:000988"])

    def test_channels_legacy_work_migration_and_resync(self):
        from app.db import _migrate_channels_work_ids

        raw = '{"objectId":"123","objectNonce":"000987"}'
        with Session(self.db) as session:
            work = AccountWork(platform="shipinhao", account_id=1, item_id="123", raw_json=raw)
            session.add(work)
            session.commit()
            pk = work.id
        with self.db.begin() as connection:
            _migrate_channels_work_ids(connection)
            _migrate_channels_work_ids(connection)
        with Session(self.db) as session:
            self.assertEqual(session.get(AccountWork, pk).item_id, "000987")
            writer = AccountWorkWriter(session, 1, "shipinhao", self.now)
            row, created = writer.upsert({"item_id": "123", "raw_json": raw, "play_count": 42})
            self.assertFalse(created)
            self.assertEqual(row.id, pk)
            self.assertEqual(session.exec(select(AccountWork)).one().play_count, 42)

    def test_outbox_failure_preserves_work_commit(self):
        self.subscribe(ACCOUNT_WORK_UPSERTED)
        with Session(self.db) as session:
            session.exec(text("""
                CREATE TRIGGER reject_webhook BEFORE INSERT ON webhookevent
                BEGIN SELECT RAISE(ABORT, 'outbox unavailable'); END
            """))
            session.commit()
        with Session(self.db) as session, self.assertLogs("creatorhub.webhook", level="ERROR"):
            writer = AccountWorkWriter(session, 1, "shipinhao", self.now)
            writer.upsert(self.item)
            writer.flush_events()
            session.commit()
        with Session(self.db) as session:
            self.assertEqual(session.exec(select(AccountWork)).one().item_id, "123")
            self.assertEqual(session.exec(select(WebhookEvent)).all(), [])

    async def test_data_events_do_not_use_business_queue_capacity(self):
        with Session(self.db) as session:
            data = enqueue_event(session, ACCOUNT_WORK_UPSERTED, {})
            alert = enqueue_event(session, "work.health_alert", {})
            session.commit()
            data_id, alert_id = data.id, alert.id
        with (
            patch("app.event_center.get_session", side_effect=lambda: Session(self.db)),
            patch("app.event_center.dispatch_event", new_callable=AsyncMock) as dispatch,
        ):
            await dispatch_pending(1, data_events=False)
            dispatch.assert_awaited_once_with(alert_id)
            dispatch.reset_mock()
            await dispatch_pending(1, data_events=True)
            dispatch.assert_awaited_once_with(data_id)

    async def test_media_urls_and_bound_author_are_included_in_delivery(self):
        self.subscribe(ACCOUNT_WORK_UPSERTED)
        with Session(self.db) as session:
            session.add(DouyinAccount(
                id=1, platform="douyin", sec_uid="platform-123", uid="alternate-id",
                douyin_id="creator123", nickname="作品作者", avatar="//media.example.com/avatar.jpg",
                cookie="private-cookie", creator_storage_state="private-state", proxy="private-proxy",
            ))
            session.commit()
        video_url = "https://media.example.com/work.mp4?signature=abc"
        cover = "https://media.example.com/cover.jpg"
        initial = {
            "item_id": "123",
            "raw_json": json.dumps({"aweme_id": "123", "video": {"duration": 12500, "play_addr": {"url_list": [video_url]}}}),
        }

        for item in (initial, {"item_id": "123", "cover_url": cover}, {"item_id": "123", "cover_url": cover}):
            with Session(self.db) as session:
                writer = AccountWorkWriter(session, 1, "douyin", self.now)
                writer.upsert(item)
                writer.flush_events()
                session.commit()

        with Session(self.db) as session:
            events = session.exec(select(WebhookEvent).order_by(WebhookEvent.id)).all()
            self.assertEqual(len(events), 2)
            created, updated = (json.loads(event.payload_json) for event in events)
            self.assertIsNone(created["record"]["cover_url"])
            self.assertEqual(updated["record"]["cover_url"], cover)
            self.assertEqual(updated["record"]["video_url"], video_url)
            event_id = events[-1].id

        with (
            patch("app.event_center.get_session", side_effect=lambda: Session(self.db)),
            patch("app.event_center.send_webhook_request", new_callable=AsyncMock) as send,
        ):
            send.return_value = {"ok": True, "status_code": 204}
            await dispatch_event(event_id)
        record = send.await_args.kwargs["envelope"]["data"]["record"]
        self.assertEqual(record["video_url"], video_url)
        self.assertEqual(record["duration"], 12500)
        self.assertNotIn("duration_seconds", record)
        self.assertEqual(record["cover_url"], cover)
        self.assertEqual(record["author"], {
            "account_id": 1,
            "platform": "DOUYIN",
            "platform_user_id": "platform-123",
            "handle": "creator123",
            "nickname": "作品作者",
            "avatar_url": "https://media.example.com/avatar.jpg",
        })
        self.assertEqual(record["platform"], "DOUYIN")
        self.assertNotIn("private-", json.dumps(record))

    def test_outbound_platform_codes_leave_database_and_aggregate_keys_intact(self):
        self.subscribe(ACCOUNT_WORK_UPSERTED)
        platforms = {
            "douyin": "DOUYIN",
            "kuaishou": "KUAISHOU",
            "xhs": "XIAOHONGSHU",
            "shipinhao": "WECHAT_CHANNELS",
            "youtube": "youtube",
        }
        with Session(self.db) as session:
            for account_id, platform in enumerate(platforms, start=1):
                session.add(DouyinAccount(id=account_id, platform=platform))
                writer = AccountWorkWriter(session, account_id, platform, self.now)
                writer.upsert({"item_id": "123"})
                writer.flush_events()
            session.commit()

        with Session(self.db) as session:
            works = session.exec(select(AccountWork).order_by(AccountWork.account_id)).all()
            events = session.exec(select(WebhookEvent).order_by(WebhookEvent.id)).all()
            self.assertEqual([work.platform for work in works], list(platforms))
            for account_id, (platform, expected) in enumerate(platforms.items(), start=1):
                event = events[account_id - 1]
                record = json.loads(event.payload_json)["record"]
                self.assertEqual(event.aggregate_id, f"{platform}:{account_id}:123")
                self.assertEqual(record["platform"], expected)
                self.assertEqual(record["author"]["platform"], expected)

    def test_xhs_creator_duration_in_queued_event(self):
        self.subscribe(ACCOUNT_WORK_UPSERTED)
        with Session(self.db) as session:
            writer = AccountWorkWriter(session, 1, "xhs", self.now)
            writer.upsert({"item_id": "123", "media_type": "video",
                           "raw_json": '{"id":"123","video_info":{"duration":17}}'})
            writer.flush_events()
            session.commit()
            event = session.exec(select(WebhookEvent)).one()
            self.assertEqual(json.loads(event.payload_json)["record"]["duration"], 17)

    def test_duration_without_playback_url(self):
        cases = (
            ("douyin", {"duration": 12500}, 12500),
            ("kuaishou", {"photo": {"duration": "12500"}}, "12500"),
            ("xhs", {"videoInfo": {"duration": "17"}}, "17"),
            ("xhs", {"noteCard": {"video": {"capa": {"duration": 12}}}}, 12),
            ("shipinhao", {"objectDesc": {"media": [{"videoPlayLen": 12}]}}, 12000),
            ("shipinhao", {"desc": {"media": [{"videoPlayLen": "12.5"}]}}, 12500),
            ("shipinhao", {"desc": {"media": [{"videoPlayLen": 0}]}}, 0),
            ("shipinhao", {"media": [{"videoPlayLen": "bad", "durationMs": 12500}]}, 12500),
            ("shipinhao", {"media": [{"durationMs": 12500}]}, 12500),
            ("douyin", {"duration": 0}, 0),
            ("douyin", {"duration": True}, None),
        )
        for platform, raw, expected in cases:
            with self.subTest(platform=platform, raw=raw):
                row = AccountWork(platform=platform, raw_json=json.dumps(raw))
                self.assertEqual(_account_work_data(row)["duration"], expected)
                row.media_type = "images"
                self.assertIsNone(_account_work_data(row)["duration"])

    def test_media_addresses_support_platform_snapshot_shapes(self):
        url = "https://media.example.com/work.mp4"
        cases = {
            "xhs": {"noteCard": {"noteId": "123", "video": {"media": {"stream": {
                "h264": [{"masterUrl": url}],
            }}}}},
            "kuaishou": {"photo": {"id": "123", "photoUrl": url}},
        }
        for platform, raw in cases.items():
            with self.subTest(platform=platform):
                row = AccountWork(
                    platform=platform, account_id=1, item_id="123", media_type="video",
                    cover_url="//media.example.com/cover.jpg", raw_json=json.dumps(raw),
                )
                record = _account_work_data(row)
                self.assertEqual(record["cover_url"], "https://media.example.com/cover.jpg")
                self.assertEqual(record["video_url"], url)

    def test_media_addresses_do_not_include_page_links_or_encrypted_streams(self):
        cases = (
            ("douyin", "images", {"aweme_id": "123", "video": {"play_addr": {"url_list": ["https://cdn.example.com/m.mp4"]}}}),
            ("douyin", "video", {"aweme_id": "123", "video": {"bit_rate": [None]}}),
            ("youtube", "video", {"video_id": "abcdefghijk"}),
            ("shipinhao", "video", {"objectId": "123", "media": [
                {"url": "https://cdn.example.com/encrypted.mp4", "decodeKey": "12345"},
            ]}),
        )
        for platform, media_type, raw in cases:
            with self.subTest(platform=platform, media_type=media_type):
                row = AccountWork(
                    platform=platform, account_id=1, item_id="123", media_type=media_type,
                    cover_url="file:///private/cover.jpg", raw_json=json.dumps(raw),
                )
                record = _account_work_data(row)
                self.assertIsNone(record["cover_url"])
                self.assertIsNone(record["video_url"])
                self.assertIsNone(record["duration"])

    async def test_only_changed_public_data_is_sent_to_explicit_subscriber(self):
        self.subscribe("*", name="alerts")
        self.subscribe(ACCOUNT_WORK_UPSERTED)
        for offset, item in enumerate((
            self.item,
            {**self.item, "xsec_token": "another-private-token"},
            {"item_id": self.item["item_id"], "play_count": 10},
        )):
            with Session(self.db) as session:
                writer = AccountWorkWriter(session, 1, "shipinhao", self.now + timedelta(hours=offset))
                writer.upsert(item)
                writer.flush_events()
                session.commit()

        with Session(self.db) as session:
            events = session.exec(select(WebhookEvent).order_by(WebhookEvent.id)).all()
            self.assertEqual(len(events), 2)
            first, second = [json.loads(event.payload_json) for event in events]
            self.assertEqual(first["change"], "created")
            self.assertEqual(first["record"]["play_count"], 0)
            self.assertEqual(second["change"], "updated")
            self.assertEqual(second["record"]["play_count"], 10)
            self.assertNotEqual(first["event_id"], second["event_id"])
            self.assertEqual(second["observed_at"], "2026-12-17T14:00:00+00:00")
            self.assertEqual(second["record"]["share_url"], "https://weixin.qq.com/sph/example")
            self.assertNotIn("private", events[0].payload_json)
            self.assertIsNone(second["record"]["author"])
            event_id = events[1].id

        with (
            patch("app.event_center.get_session", side_effect=lambda: Session(self.db)),
            patch("app.event_center.send_webhook_request", new_callable=AsyncMock) as send,
        ):
            send.return_value = {"ok": True, "status_code": 204}
            result = await dispatch_event(event_id)
        self.assertTrue(result["ok"])
        send.assert_awaited_once()
        self.assertEqual(send.await_args.kwargs["url"], "https://example.com/receiver")
        envelope = send.await_args.kwargs["envelope"]
        self.assertEqual(envelope["type"], ACCOUNT_WORK_UPSERTED)
        self.assertEqual(envelope["aggregate_id"], "shipinhao:1:123")
        self.assertEqual(envelope["data"], second)
        self.assertEqual(envelope["data"]["schema_version"], 1)
