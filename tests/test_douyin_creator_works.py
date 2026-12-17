from datetime import datetime
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from patchright.async_api import Error as BrowserError
from sqlmodel import Session, SQLModel, create_engine, select

from app.browser.hub_works import fetch_douyin_creator_account_works
from app.config import Config
from app.engine_settings import load_persisted_engine_settings, save_engine_settings
from app.engine.growth_eval import evaluate_and_persist_samples
from app.engine.growth_fetch import _sample_from_account_work_dict
from app.engine.health_probes import HealthProbeMixin
from app.models import AccountStatSnapshot, AccountWork, DouyinAccount, WorkGrowthWatch, WorkTrackedItem
from app.services.douyin_account_works import (
    GROWTH_WORKS_READ, HEALTH_WORKS_READ, MANUAL_WORKS_READ, DouyinWorksRoute, read_douyin_account_works,
)


def response(payload):
    return {"status": 200, "redirected": False, "body": json.dumps(payload)}


class DouyinCreatorWorksTests(unittest.IsolatedAsyncioTestCase):
    def test_source_setting_persists_and_overrides_login_state(self):
        creator = DouyinAccount(creator_storage_state="saved")
        profile = DouyinAccount()
        cfg = Config()
        self.assertEqual(cfg.engine.douyin_account_works_source, "auto")
        self.assertEqual(DouyinWorksRoute.resolve(cfg, creator).source, "creator")
        self.assertTrue(DouyinWorksRoute.resolve(cfg, profile).allow_cli)
        db = create_engine("sqlite://")
        try:
            SQLModel.metadata.create_all(db)
            with patch("app.engine_settings.get_session", side_effect=lambda: Session(db)):
                result = save_engine_settings(cfg, {"douyin_account_works_source": "profile"})
                self.assertEqual(result["values"]["douyin_account_works_source"], "profile")
                route = DouyinWorksRoute.resolve(cfg, creator)
                self.assertEqual(route.source, "profile")
                self.assertFalse(route.allow_cli)
                save_engine_settings(cfg, {"douyin_account_works_source": "creator"})
                restarted = Config()
                self.assertTrue(load_persisted_engine_settings(restarted))
                self.assertEqual(DouyinWorksRoute.resolve(restarted, profile).source, "creator")
        finally:
            db.dispose()

    async def test_creator_route_preserves_partial_results_for_each_caller(self):
        cfg = Config()
        cfg.engine.douyin_account_works_source = "creator"
        cfg.engine.douyin_read_mode = "api"
        account = DouyinAccount()
        route = DouyinWorksRoute.resolve(cfg, account)
        works = [{"item_id": "one"}]
        with (
            patch("app.services.douyin_account_works.fetch_douyin_creator_account_works",
                  AsyncMock(return_value=(works, "分页失败"))) as creator,
            patch("app.services.douyin_account_works.fetch_douyin_account_works_api", AsyncMock()) as api,
            patch("app.services.douyin_account_works._read_cli", AsyncMock()) as cli,
        ):
            for policy in (MANUAL_WORKS_READ, HEALTH_WORKS_READ, GROWTH_WORKS_READ):
                result = await read_douyin_account_works(
                    cfg, object(), account, object(), route, policy, user_agent="test",
                )
                self.assertEqual(result, (works, "creator", "分页失败"))
        self.assertEqual(creator.await_count, 3)
        api.assert_not_awaited()
        cli.assert_not_awaited()

    async def test_profile_route_falls_back_only_for_compatible_failure(self):
        cfg = Config()
        cfg.engine.douyin_account_works_source = "profile"
        account = DouyinAccount(creator_storage_state="saved")
        route = DouyinWorksRoute.resolve(cfg, account)
        works = [{"item_id": "one"}]
        with (
            patch("app.services.douyin_account_works.fetch_douyin_account_works_api",
                  AsyncMock(side_effect=[([], "network_error:timeout"), ([], "HTTP 403")])),
            patch("app.services.douyin_account_works.fetch_account_works",
                  AsyncMock(return_value=(works, ""))) as profile,
            patch("app.services.douyin_account_works._read_cli", AsyncMock()) as cli,
        ):
            result = await read_douyin_account_works(
                cfg, object(), account, object(), route, MANUAL_WORKS_READ, user_agent="test",
            )
            self.assertEqual(result, (works, "browser_fallback", ""))
            result = await read_douyin_account_works(
                cfg, object(), account, object(), route, HEALTH_WORKS_READ, user_agent="test",
            )
            self.assertEqual(result, ([], "api", "HTTP 403"))
        profile.assert_awaited_once()
        cli.assert_not_awaited()

    async def fetch(self, payloads, max_pages=2):
        page = SimpleNamespace(
            url="https://creator.douyin.com/creator-micro/content/manage",
            goto=AsyncMock(), evaluate=AsyncMock(
                side_effect=[payload if isinstance(payload, Exception) else response(payload) for payload in payloads],
            ),
        )
        manager = SimpleNamespace(new_page=AsyncMock(return_value=page), finish_page=AsyncMock())
        identity = object()
        with (
            patch("app.browser.douyin_creator_works.douyin_login_prompt_visible", AsyncMock(return_value=False)),
            patch("app.browser.douyin_creator_works.asyncio.sleep", AsyncMock()),
        ):
            works, err = await fetch_douyin_creator_account_works(
                manager, identity, max_pages=max_pages, block_media=False)
        manager.finish_page.assert_awaited_once_with(identity, page)
        return works, err, page

    async def test_creator_pagination_raw_counts_and_growth_snapshot(self):
        raw = {"aweme_id": "7000000000000000001", "statistics": {"play_count": 0, "digg_count": 3}}
        works, error, page = await self.fetch([
            {"status_code": 0, "aweme_list": [raw], "has_more": 1, "max_cursor": 123456},
            {"status_code": 0, "aweme_list": [
                {"aweme_id": "2"},
                {"aweme_id": "3", "statistics": {"play_count": 116423}},
            ], "has_more": 0},
        ])
        self.assertEqual(error, "")
        self.assertEqual(len(works), 3)
        next_url = page.evaluate.await_args.args[1]
        self.assertEqual(parse_qs(urlsplit(next_url).query)["max_cursor"], ["123456"])
        self.assertEqual(json.loads(works[0]["raw_json"]), raw)
        self.assertEqual(works[0]["play_count"], 0)
        self.assertEqual(works[0]["like_count"], 3)
        self.assertIsNone(works[0]["comment_count"])
        self.assertIsNone(works[1]["play_count"])

        db = create_engine("sqlite://")
        SQLModel.metadata.create_all(db)
        with Session(db) as session:
            session.add(DouyinAccount(id=1))
            session.add(WorkGrowthWatch(id=1, account_id=1, platform="douyin", scope_kind="account"))
            session.commit()
        samples = [_sample_from_account_work_dict("douyin", work, source="creator")
                   for work in (works[0], works[2])]
        with patch("app.engine.growth_eval.get_session", side_effect=lambda: Session(db)):
            result = evaluate_and_persist_samples(1, samples, source="creator")
        self.assertTrue(result["ok"])
        with Session(db) as session:
            rows = {work.item_id: work.play_count for work in session.exec(select(AccountWork))}
            self.assertEqual(rows, {"7000000000000000001": 0, "3": 116423})
            snapshot = session.exec(select(AccountStatSnapshot)).one()
            self.assertEqual(snapshot.total_like, 3)
            self.assertEqual(snapshot.total_play, 116423)
        db.dispose()

    async def test_health_snapshot_uses_saved_works_and_skips_private_zero_alert(self):
        db = create_engine("sqlite://")
        self.addCleanup(db.dispose)
        SQLModel.metadata.create_all(db)
        probe = HealthProbeMixin()
        probe.cfg = Config()
        probe.cfg.engine.work_health_stat_snapshots = True
        published = int(time.time() - 7 * 3600)
        private = {"item_id": "private", "create_time": published, "play_count": 0,
                   "raw_json": '{"status":{"private_status":1}}'}
        public_zero = {"item_id": "public-zero", "create_time": published, "play_count": 0}
        with (
            patch("app.engine.health_probes.get_session", side_effect=lambda: Session(db)),
            patch("app.engine.health_probes.thumb_cache.schedule_thumb_prewarm"),
            patch("app.engine.health_probes.broadcast_notification", AsyncMock()) as notify,
        ):
            await probe._eval_work_health(1, "douyin", [
                {"item_id": "older-page", "play_count": 750},
                {"item_id": "first-page", "play_count": 250},
            ], reliable_play_count=True)
            await probe._eval_work_health(1, "douyin", [
                {"item_id": "first-page", "play_count": 250}, private, public_zero,
            ], reliable_play_count=True)

        notify.assert_awaited_once()
        self.assertIn("public-zero", notify.await_args.args[2])
        with Session(db) as session:
            self.assertEqual(session.exec(select(AccountStatSnapshot)).one().total_play, 1000)
            row = session.exec(select(AccountWork).where(AccountWork.item_id == "private")).one()
            self.assertEqual(row.play_count, 0)
            self.assertFalse(row.zero_play_alerted)

    def test_growth_keeps_private_zero_and_reports_analytics_warning(self):
        db = create_engine("sqlite://")
        self.addCleanup(db.dispose)
        SQLModel.metadata.create_all(db)
        with Session(db) as session:
            session.add(DouyinAccount(id=1))
            session.add(WorkGrowthWatch(
                id=1, account_id=1, platform="douyin", scope_kind="account", health_alert_enabled=True,
            ))
            session.commit()

        now = datetime.now()
        published = int(now.timestamp() - 7 * 3600)
        works = [
            {"item_id": "private", "create_time": published, "play_count": 0,
             "raw_json": '{"status":{"private_status":"1"}}'},
            {"item_id": "public-zero", "create_time": published, "play_count": 0},
            {"item_id": "public-positive", "create_time": published, "play_count": 1},
        ]
        samples = [_sample_from_account_work_dict("douyin", work, source="creator") for work in works]
        warning = "抖音作品分析读取受限（HTTP 429）"
        with patch("app.engine.growth_eval.get_session", side_effect=lambda: Session(db)):
            result = evaluate_and_persist_samples(1, samples, source="creator", now=now, analytics_warning=warning)

        self.assertTrue(result["ok"])
        with Session(db) as session:
            flags = {row.item_id: row.zero_play_alerted for row in session.exec(select(WorkTrackedItem))}
            self.assertEqual(flags, {"private": False, "public-zero": True, "public-positive": False})
            watch = session.get(WorkGrowthWatch, 1)
            self.assertEqual(watch.last_error, warning)
            self.assertIsNotNone(watch.last_success_at)

    async def test_creator_session_required_and_partial_results(self):
        works, error, _ = await self.fetch([{"status_code": 8}])
        self.assertFalse(works)
        self.assertTrue(error.startswith("creator_session_required:"))

        works, error, _ = await self.fetch([
            {"status_code": 0, "aweme_list": [{"aweme_id": "one"}], "has_more": 1, "max_cursor": 123456},
            {"status_code": 8},
        ])
        self.assertEqual([work["item_id"] for work in works], ["one"])
        self.assertTrue(error.startswith("creator_session_required:"))

    async def test_interrupted_browser_request_retries_same_cursor_once(self):
        works, error, page = await self.fetch([
            BrowserError("Page.evaluate: TypeError: Failed to fetch"),
            {"status_code": 0, "aweme_list": [{"aweme_id": "one"}], "has_more": 0},
        ])
        self.assertEqual([work["item_id"] for work in works], ["one"])
        self.assertEqual(error, "")
        self.assertEqual(page.evaluate.await_count, 2)
        self.assertEqual(page.evaluate.await_args_list[0], page.evaluate.await_args_list[1])

    async def test_interrupted_request_then_expired_session_returns_relogin_hint(self):
        works, error, page = await self.fetch([
            BrowserError("Page.evaluate: TypeError: Failed to fetch"),
            {"status_code": 8},
        ])
        self.assertEqual(works, [])
        self.assertTrue(error.startswith("creator_session_required:"))
        self.assertEqual(page.evaluate.await_count, 2)

    async def test_repeated_interruption_reports_network_error_with_page_number(self):
        works, error, page = await self.fetch([
            BrowserError("Page.evaluate: TypeError: Failed to fetch"),
            BrowserError("Page.evaluate: TypeError: Failed to fetch"),
        ])
        self.assertEqual(works, [])
        self.assertIn("读取第 1 页作品", error)
        self.assertIn("network_error:", error)
        self.assertEqual(page.evaluate.await_count, 2)

    async def test_empty_page_is_only_confirmed_with_terminal_pagination(self):
        works, error, _ = await self.fetch([
            {"status_code": 0, "aweme_list": [], "has_more": 0},
        ])
        self.assertEqual((works, error), ([], "empty_confirmed"))

        works, error, _ = await self.fetch([
            {"status_code": 0, "aweme_list": [], "has_more": 1, "max_cursor": 0},
        ])
        self.assertFalse(works)
        self.assertIn("游标", error)
