"""Platform-specific browser login and remote identity verification."""
from dataclasses import dataclass
from typing import Callable

from app import browser
from app.browser.login_platforms import _KS_CREATOR_COOKIES
from app.browser.login_xhs import _XHS_CREATOR_COOKIES
from app.platforms.douyin import parse_self_user as parse_douyin_self_user
from app.platforms.kuaishou import parse_self_user as parse_ks_self_user
from app.platforms.xhs import parse_self_user as parse_xhs_self_user
from app.platforms.xhs.creator_api import parse_creator_user


async def _channels_profile(manager, identity):
    from app.platforms.channels import parse_self_user as parse_channels_self_user
    from app.services import account_profiles

    profile, _ = await account_profiles._fetch_channels_profile_with_retry(identity)
    return parse_channels_self_user(profile)


async def _douyin_creator_profile(manager, identity):
    profile, _ = await browser.fetch_self_profile(manager, identity)
    return parse_douyin_self_user(profile or {})


async def _xhs_creator_profile(manager, identity):
    raw, _ = await browser.fetch_xhs_creator_profile(manager, identity, isolated_login=True)
    return parse_creator_user(raw or {})


async def _xhs_read_profile(manager, identity):
    return parse_xhs_self_user(identity.observed_login_profile or {})


async def _ks_read_profile(manager, identity):
    raw, _ = await browser.fetch_ks_self_profile(manager, identity)
    return parse_ks_self_user(raw)


async def _ks_creator_profile(manager, identity):
    raw, _ = await browser.fetch_ks_creator_profile(manager, identity)
    return parse_ks_self_user(raw)


@dataclass(frozen=True)
class LoginStrategy:
    login: Callable
    remote_host: str = ""
    verify_profile: Callable | None = None
    verification_markers: tuple[str, ...] = ()
    timeout_seconds: int | None = None
    creator_cookies: frozenset = frozenset()
    creator_cookie_host: str = ""
    verify_new_account: bool = False

    async def run(self, manager, identity, *, reauth, interaction, on_verification):
        options = {"force_reauth": True} if reauth else {}
        if self.timeout_seconds:
            options["timeout_seconds"] = self.timeout_seconds
        if self.verification_markers:
            async def report(url):
                await on_verification(any(marker in str(url).lower()
                                          for marker in self.verification_markers))
            options["status_callback"] = report
        if interaction is not None:
            options.update(on_page_ready=interaction.page_ready, timeout_seconds=300)
        return await self.login(manager, identity, **options)


_STRATEGIES = {
    ("douyin", False): LoginStrategy(browser.interactive_login),
    ("douyin", True): LoginStrategy(
        browser.interactive_creator_login, "douyin.com", _douyin_creator_profile, verify_new_account=True,
    ),
    ("xhs", False): LoginStrategy(
        browser.interactive_xhs_login, "xiaohongshu.com", _xhs_read_profile,
        ("/website-login/captcha", "/website-login/error", "error_code=300011",
         "error_code=300012", "error_code=300013", "error_code=300015",
         "redcaptcha", "captcha-verify"), 300,
    ),
    ("xhs", True): LoginStrategy(
        browser.interactive_xhs_creator_login, "xiaohongshu.com", _xhs_creator_profile,
        creator_cookies=frozenset(_XHS_CREATOR_COOKIES),
        creator_cookie_host="creator.xiaohongshu.com",
    ),
    ("shipinhao", False): LoginStrategy(
        browser.interactive_channels_login, "weixin.qq.com", _channels_profile,
    ),
    ("kuaishou", False): LoginStrategy(
        browser.interactive_ks_login, "kuaishou.com", _ks_read_profile, verify_new_account=True,
    ),
    ("kuaishou", True): LoginStrategy(
        browser.interactive_ks_creator_login, "kuaishou.com", _ks_creator_profile,
        creator_cookies=frozenset(_KS_CREATOR_COOKIES), creator_cookie_host="cp.kuaishou.com",
        verify_new_account=True,
    ),
    ("rednote", False): LoginStrategy(
        browser.interactive_rednote_login,
        verification_markers=("/website-login/captcha", "error_code=300012"),
        timeout_seconds=300,
    ),
    ("rednote", True): LoginStrategy(browser.interactive_rednote_creator_login),
    ("tiktok", False): LoginStrategy(browser.interactive_tiktok_login),
    ("bilibili", False): LoginStrategy(browser.interactive_bilibili_login),
    ("instagram", False): LoginStrategy(browser.interactive_instagram_login),
    ("twitter", False): LoginStrategy(browser.interactive_twitter_login),
    ("facebook", False): LoginStrategy(browser.interactive_facebook_login),
    ("youtube", False): LoginStrategy(browser.interactive_youtube_login),
}


def login_strategy(platform, creator):
    return (_STRATEGIES.get((platform, creator)) or _STRATEGIES.get((platform, False))
            or _STRATEGIES["douyin", creator])


def remote_login_scopes():
    scopes = {}
    for (platform, creator), strategy in _STRATEGIES.items():
        if strategy.remote_host and strategy.verify_profile:
            scopes.setdefault(platform, []).append("creator" if creator else "read")
    return scopes


def relogin_uses_creator(account, scope):
    platform = account.platform
    if (platform, True) not in _STRATEGIES:
        return False
    if scope != "auto":
        return scope == "creator"
    if platform == "xhs" and account.xhs_read_expired != account.xhs_creator_expired:
        return account.xhs_creator_expired
    if platform in {"xhs", "rednote", "kuaishou"}:
        return bool(account.creator_storage_state) and not bool(account.storage_state)
    return bool(account.creator_storage_state)
