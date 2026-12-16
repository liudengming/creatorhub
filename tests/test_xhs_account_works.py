import json
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlmodel import Session, SQLModel, create_engine, select

from app.browser.hub_works import fetch_account_works
from app.engine_settings import EngineSettingsPatch
from app.engine.growth_eval import GrowthSample, evaluate_and_persist_samples
from app.engine.growth_fetch import _sample_from_account_work_dict
from app.models import WorkGrowthWatch, WorkTrackedItem
from app.risk import RiskCategory, classify_platform_error


class CreatorPage:
    def __init__(self, pages, *, status=200):
        self.pages = iter(pages)
        self.status = status
        self.listener = None

    def on(self, event, listener):
        assert event == "response"
        self.listener = listener

    async def goto(self, url, **kwargs):
        self.url = url
        self.emit_next()

    def emit_next(self):
        data = next(self.pages)
        self.listener(SimpleNamespace(
            url="https://creator.xiaohongshu.com/api/galaxy/v2/creator/note/user/posted?tab=0",
            status=self.status,
            json=AsyncMock(return_value={"code": 0, "data": data}),
        ))


class XhsAccountWorkSourceTests(unittest.IsolatedAsyncioTestCase):
    async def _fetch_creator(self, page):
        @asynccontextmanager
        async def visible_page(_identity, **kwargs):
            yield page

        async def click_next(*args, **kwargs):
            page.emit_next()
            return True

        manager = SimpleNamespace(visible_page=visible_page)
        with patch("app.browser.xhs_fetcher.human_click_first", side_effect=click_next), patch(
                "app.browser.hub_works._self_profile_link", new_callable=AsyncMock) as profile:
            result = await fetch_account_works(
                manager, SimpleNamespace(account_id=1), "xhs", "",
                max_scrolls=2, xhs_account_works_source="creator",
            )
            profile.assert_not_awaited()
            return result

    async def test_creator_source_paginates_and_preserves_raw_metrics(self):
        note = {"id": "one", "view_count": 453, "likes": 5, "comments_count": 1,
                "collected_count": 0, "shared_count": 1, "impression": 600,
                "images_list": [{"url": "https://example.com/cover.jpg"}]}
        page = CreatorPage([
            {"notes": [note], "hasMore": True},
            {"notes": [note, {"noteId": "two", "impression": 100},
                       {"noteId": "three", "playCount": 0, "view_count": 12}], "hasMore": False},
        ])
        works, error = await self._fetch_creator(page)
        self.assertEqual(error, "")
        self.assertEqual([work["item_id"] for work in works], ["one", "two", "three"])
        self.assertEqual(works[0]["play_count"], 453)
        self.assertEqual(works[0]["cover_url"], "https://example.com/cover.jpg")
        self.assertEqual([works[0][key] for key in ("like_count", "comment_count", "collect_count", "share_count")],
                         [5, 1, 0, 1])
        self.assertIsNone(works[1]["play_count"])
        self.assertEqual(works[2]["play_count"], 0)
        self.assertEqual(_sample_from_account_work_dict("xhs", works[2]).play_count, 0)
        self.assertEqual(json.loads(works[0]["raw_json"]), note)

    async def test_duplicate_page_propagates_partial_result(self):
        page = CreatorPage([
            {"notes": [{"id": "one"}], "hasMore": True},
            {"notes": [{"id": "one"}], "hasMore": True},
        ])
        works, error = await self._fetch_creator(page)
        self.assertEqual([work["item_id"] for work in works], ["one"])
        self.assertIn("分页未返回新的作品", error)

    async def test_creator_session_failure_does_not_invalidate_main_login(self):
        works, error = await self._fetch_creator(CreatorPage([{}], status=401))
        self.assertEqual(works, [])
        self.assertTrue(error.startswith("creator_session_required:"))
        self.assertNotEqual(classify_platform_error(error)[0], RiskCategory.AUTH)

    async def test_profile_source_remains_default(self):
        with patch("app.browser.hub_works._self_profile_link", new_callable=AsyncMock,
                   return_value=("https://www.xiaohongshu.com/user/profile/id", "id")) as profile, patch(
                       "app.browser.hub_works.fetch_xhs_notes", new_callable=AsyncMock,
                       return_value=([{"note_id": "one"}], None, "")) as fetch:
            works, error = await fetch_account_works(None, object(), "xhs", "")
        self.assertEqual(error, "")
        self.assertEqual(works[0]["item_id"], "one")
        profile.assert_awaited_once()
        fetch.assert_awaited_once()
        self.assertEqual(EngineSettingsPatch(xhs_account_works_source="creator").xhs_account_works_source, "creator")


class XhsGrowthCoverageTests(unittest.TestCase):
    def test_partial_scan_preserves_unseen_active_work(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        SQLModel.metadata.create_all(engine)
        with Session(engine) as session:
            watch = WorkGrowthWatch(platform="xhs", scope_kind="account")
            session.add(watch)
            session.flush()
            watch_id = watch.id
            session.add(WorkTrackedItem(
                watch_id=watch_id, platform="xhs", item_id="unseen", active_in_scope=True,
            ))
            session.commit()

        with patch("app.engine.growth_eval.get_session", side_effect=lambda: Session(engine)):
            sample = GrowthSample(item_id="seen", like_count=10)
            result = evaluate_and_persist_samples(watch_id, [sample], partial_warning="分页未返回")
            self.assertEqual(result["saved"], 1)
            self.assertEqual(result["tracked"], 2)
            with Session(engine) as session:
                self.assertIn("部分同步", session.get(WorkGrowthWatch, watch_id).last_error)
                self.assertTrue(session.exec(
                    select(WorkTrackedItem).where(WorkTrackedItem.item_id == "unseen")
                ).one().active_in_scope)

            result = evaluate_and_persist_samples(watch_id, [sample])
            self.assertEqual(result["tracked"], 1)
            with Session(engine) as session:
                self.assertFalse(session.exec(
                    select(WorkTrackedItem).where(WorkTrackedItem.item_id == "unseen")
                ).one().active_in_scope)
