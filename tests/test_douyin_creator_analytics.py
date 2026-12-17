from datetime import datetime
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from sqlmodel import Session, SQLModel, create_engine

from app.browser.douyin_creator_analytics import fetch_douyin_creator_analytics, parse_douyin_analytics
from app.services.account_works import AccountWorkWriter
from app.config import Config
from app.models import DouyinAccount
from app.risk import RiskCategory, classify_platform_error
from app.services.douyin_account_works import (
    ANALYTICS_WARNING_PREFIX, MANUAL_WORKS_READ, DouyinWorksRoute,
    _enrich_creator_analytics, read_douyin_account_works,
)


class DouyinCreatorAnalyticsTests(unittest.IsolatedAsyncioTestCase):
    def test_labeled_values_preserve_units_and_zero(self):
        self.assertEqual(parse_douyin_analytics(
            "播放量\n118\n完播率\n0.00%\n2s 跳出率：18.5%\n"
            "5 秒完播率\n46%\n平均播放时长：1分 2.5秒\n封面点击率\n--\n点击率\n9%",
        ), {
            "completion_rate": "0.00%",
            "bounce_rate_2s": "18.5%",
            "completion_rate_5s": "46%",
            "average_play_duration": "1分 2.5秒",
        })

    async def test_work_detail_combines_overview_and_traffic(self):
        body = SimpleNamespace(inner_text=AsyncMock(side_effect=[
            "完播率\n25%\n2秒跳出率\n30%", "5秒完播率\n50%\n平均播放时长\n6.8秒",
        ]))
        page = SimpleNamespace(
            url="https://creator.douyin.com/creator-micro/work-management/work-detail/123",
            goto=AsyncMock(return_value=SimpleNamespace(status=200)),
            locator=lambda selector: body,
        )
        manager = SimpleNamespace(new_page=AsyncMock(return_value=page), finish_page=AsyncMock())
        with (
            patch("app.browser.douyin_creator_analytics.douyin_login_prompt_visible", AsyncMock(return_value=False)),
            patch("app.browser.douyin_creator_analytics.human_click_first", AsyncMock(return_value=True)) as click,
        ):
            result, warning = await fetch_douyin_creator_analytics(manager, "identity", ["123"])
        self.assertEqual(warning, "")
        self.assertEqual(result["123"]["completion_rate"], "25%")
        self.assertEqual(result["123"]["bounce_rate_2s"], "30%")
        self.assertEqual(result["123"]["completion_rate_5s"], "50%")
        self.assertEqual(result["123"]["average_play_duration"], "6.8秒")
        click.assert_awaited_once()
        manager.finish_page.assert_awaited_once_with("identity", page)

    async def test_rate_limited_analytics_preserves_works_and_reports_risk(self):
        cfg = Config()
        account = DouyinAccount(id=1, creator_storage_state="saved")
        works = [
            {"item_id": "123", "media_type": "video", "raw_json": '{"aweme_id":"123"}'},
            {"item_id": "456", "media_type": "video", "raw_json": '{"aweme_id":"456"}'},
        ]
        page = SimpleNamespace(goto=AsyncMock(return_value=SimpleNamespace(status=429)))
        manager = SimpleNamespace(new_page=AsyncMock(return_value=page), finish_page=AsyncMock())
        identity = object()
        with (
            patch("app.services.douyin_account_works.get_session", side_effect=RuntimeError),
            patch("app.services.douyin_account_works.fetch_douyin_creator_account_works",
                  AsyncMock(return_value=(works, ""))),
        ):
            items, source, warning = await read_douyin_account_works(
                cfg, manager, account, identity, DouyinWorksRoute.resolve(cfg, account),
                MANUAL_WORKS_READ, user_agent="test",
            )
        self.assertEqual(source, "creator")
        self.assertEqual([item["item_id"] for item in items], ["123", "456"])
        self.assertEqual(items[0]["raw_json"], '{"aweme_id":"123"}')
        self.assertTrue(warning.startswith(ANALYTICS_WARNING_PREFIX))
        self.assertEqual(classify_platform_error(warning)[0], RiskCategory.RISK)
        page.goto.assert_awaited_once()
        manager.finish_page.assert_awaited_once_with(identity, page)

    async def test_enrichment_rotates_and_survives_later_list_reads(self):
        db = create_engine("sqlite://")
        self.addCleanup(db.dispose)
        SQLModel.metadata.create_all(db)
        works = [
            {"item_id": "1", "media_type": "video", "create_time": 2, "raw_json": '{"aweme_id":"1"}'},
            {"item_id": "2", "media_type": "video", "create_time": 1, "raw_json": '{"aweme_id":"2"}'},
        ]
        with Session(db) as session:
            writer = AccountWorkWriter(session, 1, "douyin", datetime(2026, 12, 17))
            writer.upsert({**works[0], "raw_json": json.dumps({
                "aweme_id": "1", "creator_analytics": {"completion_rate": "10%", "checked_at": "2026-12-17"},
            })})
            session.commit()
        with (
            patch("app.services.douyin_account_works.get_session", side_effect=lambda: Session(db)),
            patch("app.services.douyin_account_works.fetch_douyin_creator_analytics", AsyncMock(return_value=({
                "2": {"completion_rate": "40%", "bounce_rate_2s": "33%", "checked_at": "2026-12-17"},
            }, ""))) as analytics,
        ):
            await _enrich_creator_analytics(object(), object(), 1, works, limit=1, recent_works=None)
        self.assertEqual(analytics.await_args.args[2], ["2"])

        with Session(db) as session:
            writer = AccountWorkWriter(session, 1, "douyin", datetime(2026, 12, 17))
            row, _ = writer.upsert(works[1])
            self.assertEqual(json.loads(row.raw_json)["creator_analytics"]["completion_rate"], "40%")
            row, _ = writer.upsert({**works[1], "raw_json": '{"aweme_id":"2","statistics":{"play_count":55}}'})
            snapshot = json.loads(row.raw_json)
            self.assertEqual(snapshot["statistics"]["play_count"], 55)
            self.assertEqual(snapshot["creator_analytics"]["bounce_rate_2s"], "33%")
