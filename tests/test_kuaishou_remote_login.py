import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException

from app import runtime
from app.browser import login_platforms
from app.services.login_flows import _verify_remote_relogin
from app.services.login_strategies import login_strategy, remote_login_scopes


class KuaishouRemoteLoginTests(unittest.IsolatedAsyncioTestCase):
    async def test_main_and_creator_wait_for_second_factor_and_close_on_success(self):
        self.assertEqual(remote_login_scopes()["kuaishou"], ["read", "creator"])
        for creator, host, name, prompt in (
            (False, "www.kuaishou.com", "kuaishou.server.web_st", "_detect_ks_login_prompt"),
            (True, "cp.kuaishou.com", "kuaishou.web.cp.api_st", "_detect_ks_creator_login_prompt"),
        ):
            with self.subTest(creator=creator):
                page = Mock(url=f"https://{host}/", is_closed=Mock(return_value=False))
                cookie = {"name": name, "value": "fresh", "domain": host, "path": "/"}
                ctx = SimpleNamespace(cookies=AsyncMock(return_value=[cookie]), clear_cookies=AsyncMock())
                manager = SimpleNamespace(
                    open_headed=AsyncMock(return_value=ctx),
                    acquire_headed_page=AsyncMock(return_value=page),
                    close_context=AsyncMock(),
                )
                identity = SimpleNamespace(key="test", browser_backend="patchright")
                ready = Mock()
                with (
                    patch.object(login_platforms, "_goto_login_page", AsyncMock(return_value="ok")) as goto,
                    patch.object(login_platforms, "_click_ks_login_button", AsyncMock(return_value=True)),
                    patch.object(login_platforms, "_ks_login_modal_visible", AsyncMock(return_value=False)),
                    patch.object(login_platforms, prompt, AsyncMock(return_value=False)),
                    patch.object(login_platforms, "_page_has_auth_form_or_loading",
                                 AsyncMock(side_effect=[True, False])) as form,
                    patch.object(login_platforms, "human_wait", AsyncMock()),
                    patch.object(login_platforms, "_read_ks_nickname", AsyncMock(return_value="快手")),
                    patch.object(login_platforms, "capture_context_storage_state",
                                 AsyncMock(return_value={"cookies": [cookie]})),
                    patch.object(login_platforms, "_open_first_environment_check", AsyncMock()) as env_check,
                ):
                    ok, state, _ = await login_strategy("kuaishou", creator).run(
                        manager, identity, reauth=True,
                        interaction=SimpleNamespace(page_ready=ready), on_verification=AsyncMock(),
                    )
                self.assertTrue(ok)
                self.assertEqual(json.loads(state)["cookies"], [cookie])
                self.assertEqual(form.await_count, 2)
                env_check.assert_not_awaited()
                self.assertIs(goto.await_args.kwargs["focus"], False)
                ready.assert_called_once_with(page)
                manager.open_headed.assert_awaited_once_with(identity, foreground=False)
                manager.close_context.assert_awaited_once_with(identity.key)

    async def test_creator_relogin_verifies_identity_and_limits_cookie_update(self):
        strategy = login_strategy("kuaishou", True)
        identity = SimpleNamespace(bridge_states=())
        state = json.dumps({"cookies": [
            {"name": "passToken", "value": "test", "domain": ".kuaishou.com", "path": "/"},
            {"name": "session", "value": "test", "domain": "cp.kuaishou.com", "path": "/"},
        ]})
        profile = ({"profile": {"user_id": "3x-owner", "kwaiId": "owner"}}, "")
        with (
            patch.object(runtime, "browser", object()),
            patch("app.browser.fetch_ks_creator_profile", AsyncMock(return_value=profile)),
        ):
            cookies = await _verify_remote_relogin(
                identity, strategy, ("3x-owner", "owner"), state, scope_cookies=True,
            )
            with self.assertRaises(HTTPException) as mismatch:
                await _verify_remote_relogin(
                    identity, strategy, ("3x-other", "other"), state, scope_cookies=True,
                )
        self.assertEqual([cookie["name"] for cookie in cookies], ["session"])
        self.assertEqual(mismatch.exception.status_code, 409)
