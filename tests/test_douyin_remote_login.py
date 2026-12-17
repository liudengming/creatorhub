import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException

from app import runtime
from app.browser import login_platforms
from app.services.login_flows import _verify_remote_relogin
from app.services.login_strategies import login_strategy, remote_login_scopes


class DouyinRemoteLoginTests(unittest.IsolatedAsyncioTestCase):
    async def test_creator_remote_login_waits_for_auth_form_to_clear(self):
        start_url = "https://creator.douyin.com/"
        page = Mock(url=start_url, is_closed=Mock(return_value=False))
        cookie = {"name": "sessionid", "value": "fresh", "domain": ".douyin.com"}
        context = SimpleNamespace(cookies=AsyncMock(return_value=[cookie]), clear_cookies=AsyncMock())
        manager = SimpleNamespace(
            open_headed=AsyncMock(return_value=context),
            acquire_headed_page=AsyncMock(return_value=page),
            close_context=AsyncMock(),
        )
        interaction = SimpleNamespace(page_ready=Mock())
        identity = SimpleNamespace(key="test", browser_backend="patchright")

        self.assertEqual(remote_login_scopes()["douyin"], ["creator"])
        with (
            patch.object(login_platforms, "_goto_login_page", AsyncMock(return_value="ok")) as goto,
            patch.object(login_platforms, "_page_has_auth_form_or_loading",
                         AsyncMock(side_effect=[True, False])) as form_visible,
            patch.object(login_platforms, "douyin_login_prompt_visible", AsyncMock(return_value=False)),
            patch.object(login_platforms, "human_click_first", AsyncMock()),
            patch.object(login_platforms, "human_wait", AsyncMock()),
            patch.object(login_platforms, "_read_nickname", AsyncMock(return_value="creator")),
            patch.object(login_platforms, "capture_context_storage_state",
                         AsyncMock(return_value={"cookies": [cookie]})),
        ):
            ok, _, nickname = await login_strategy("douyin", True).run(
                manager, identity, reauth=True, interaction=interaction, on_verification=AsyncMock(),
            )

        self.assertTrue(ok)
        self.assertEqual(nickname, "creator")
        interaction.page_ready.assert_called_once_with(page)
        goto.assert_awaited_once_with(page, start_url, identity=identity, focus=False)
        self.assertEqual(form_visible.await_count, 2)
        context.clear_cookies.assert_awaited_once()
        manager.close_context.assert_awaited_once_with(identity.key)

    async def test_creator_remote_relogin_rejects_different_account(self):
        identity = SimpleNamespace(bridge_states=())
        strategy = login_strategy("douyin", True)
        with (
            patch.object(runtime, "browser", object()),
            patch("app.browser.fetch_self_profile",
                  AsyncMock(return_value=({"sec_uid": "different", "unique_id": "other"}, ""))),
            self.assertRaises(HTTPException) as conflict,
        ):
            await _verify_remote_relogin(
                identity, strategy, ("original", "owner"), "{}", scope_cookies=False,
            )
        self.assertEqual(conflict.exception.status_code, 409)
