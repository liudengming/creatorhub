"""Shared platform session verification and account persistence."""
from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
import json
from tempfile import TemporaryDirectory
from typing import Callable

from sqlmodel import Session, select

from app import browser, runtime
from app.browser.identity import Identity
from app.browser.storage_state import merge_state_origins
from app.models import DouyinAccount
from app.profiles import ensure_identity
from app.platforms.channels import parse_self_user as parse_channels
from app.platforms.douyin import parse_self_user as parse_douyin
from app.platforms.kuaishou import parse_self_user as parse_kuaishou
from app.platforms.xhs import parse_self_user as parse_xhs
from app.platforms.xhs.creator_api import parse_creator_user as parse_xhs_creator
from app.services.session_keepalive import domain_allowed_for_platform


@dataclass(frozen=True)
class AccountSessionAdapter:
    fetch_profile: Callable
    parse_profile: Callable
    fields: tuple[str, ...]
    browser_required: bool = True

    async def verify(self, platform: str, state: str, user_agent: str) -> tuple[dict, str]:
        if not self.browser_required:
            raw, error = await self.fetch_profile(state, user_agent=user_agent)
            return self.parse_profile(raw or {}), error
        manager = runtime.browser
        if manager is None:
            raise RuntimeError("browser_unavailable")
        with TemporaryDirectory(prefix="creatorhub-report-") as profile_dir:
            identity = Identity(
                account_id=None, profile_dir=profile_dir, identity_mode="native",
                browser_backend="local", platform=platform,
                ua=user_agent, bridge_states=(state,),
            )
            try:
                raw, error = await self.fetch_profile(manager, identity)
                return self.parse_profile(raw or {}), error
            finally:
                with suppress(Exception):
                    await manager.close_context(identity.key)


async def _xhs_read_profile(state: str, *, user_agent: str):
    from app.services.account_profiles import _xhs_profile

    return await _xhs_profile(state, user_agent=user_agent)


async def _douyin_creator_profile(manager, identity):
    from app.browser.douyin_creator_works import fetch_douyin_creator_works

    profile, error = await browser.fetch_self_profile(manager, identity)
    if error or not profile:
        return profile, error
    # The main-site profile supplies the account ID. Separately verify that
    # these same credentials can open the creator workspace, even with zero works.
    _, error = await fetch_douyin_creator_works(
        manager, identity, max_pages=1, target_items=1, block_media=True,
    )
    if error == "empty_confirmed" or error.startswith("已达到单次采集上限"):
        error = ""
    return profile, error


READ_SESSION_FIELDS = ("storage_state",)
_CREATOR = ("creator_storage_state",)
SHARED_SESSION_FIELDS = READ_SESSION_FIELDS + _CREATOR

_ADAPTERS = {
    ("douyin", "read"): AccountSessionAdapter(browser.fetch_self_profile, parse_douyin, READ_SESSION_FIELDS),
    ("douyin", "creator"): AccountSessionAdapter(_douyin_creator_profile, parse_douyin, _CREATOR),
    ("xhs", "read"): AccountSessionAdapter(_xhs_read_profile, parse_xhs, READ_SESSION_FIELDS, browser_required=False),
    ("xhs", "creator"): AccountSessionAdapter(browser.fetch_xhs_creator_profile, parse_xhs_creator, _CREATOR),
    ("kuaishou", "read"): AccountSessionAdapter(browser.fetch_ks_self_profile, parse_kuaishou, READ_SESSION_FIELDS),
    ("kuaishou", "creator"): AccountSessionAdapter(browser.fetch_ks_creator_profile, parse_kuaishou, _CREATOR),
    ("shipinhao", "shared"): AccountSessionAdapter(browser.fetch_channels_self_profile, parse_channels, SHARED_SESSION_FIELDS),
}


def session_scope(platform: str, creator: bool) -> str:
    return "shared" if platform == "shipinhao" else ("creator" if creator else "read")


def session_adapter(platform: str, scope: str) -> AccountSessionAdapter | None:
    return _ADAPTERS.get((platform, scope))


def platform_session_state(platform: str, value: str) -> str:
    state = json.loads(value)
    cookies = [
        cookie for cookie in state["cookies"]
        if isinstance(cookie, dict) and isinstance(cookie.get("domain"), str)
        and domain_allowed_for_platform(platform, cookie["domain"])
    ]
    if not cookies:
        raise ValueError("missing_platform_cookies")
    origins = merge_state_origins(state, None, platform=platform)
    return json.dumps({"cookies": cookies, "origins": origins}, separators=(",", ":"))


def find_session_account(session: Session, platform: str, *, uid: str = "",
                         sec_uid: str = "", handle: str = "") -> DouyinAccount | None:
    """Match a known platform identity, preferring the primary IDs supplied by the caller."""
    for column, value in ((DouyinAccount.uid, uid), (DouyinAccount.sec_uid, sec_uid),
                          (DouyinAccount.douyin_id, handle)):
        if value:
            account = session.exec(select(DouyinAccount).where(
                DouyinAccount.platform == platform, column == value,
            ).order_by(DouyinAccount.id)).first()
            if account is not None:
                return account
    return None


def persist_account_session(
    session: Session, account: DouyinAccount, state: str, *, fields: tuple[str, ...],
    cookie: str | None = None, increment_revision: bool = True, assign_proxy: bool = False,
) -> None:
    """Apply session changes inside the caller's transaction."""
    for field in fields:
        setattr(account, field, state)
    if cookie is not None:
        account.cookie = cookie
    if increment_revision:
        account.login_revision += 1
    session.add(account)
    session.flush()
    ensure_identity(account, runtime.cfg, session=session, assign_proxy=assign_proxy)
