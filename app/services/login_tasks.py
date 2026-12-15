"""Coordinate interactive login tasks and their browser interaction adapters."""
from __future__ import annotations

import asyncio
import uuid
import logging
from contextlib import AsyncExitStack, contextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable

from fastapi import HTTPException
from patchright.async_api import Page

from app import runtime


class LoginStatus(str, Enum):
    QUEUED = "queued"
    OPENING = "opening"
    WAITING = "waiting"
    VERIFICATION = "verification"
    VALIDATING = "validating"
    PERSISTED = "persisted"
    CONFIRMED = "confirmed"
    EXPIRED = "expired"
    ERROR = "error"


CANCELLABLE = {LoginStatus.QUEUED, LoginStatus.OPENING, LoginStatus.WAITING, LoginStatus.VERIFICATION}
ACTIVE = CANCELLABLE | {LoginStatus.VALIDATING, LoginStatus.PERSISTED}
TERMINAL = {LoginStatus.CONFIRMED, LoginStatus.EXPIRED, LoginStatus.ERROR}
_TRANSITIONS = {
    LoginStatus.QUEUED: {LoginStatus.OPENING} | TERMINAL,
    LoginStatus.OPENING: {LoginStatus.WAITING} | TERMINAL,
    LoginStatus.WAITING: {LoginStatus.VERIFICATION, LoginStatus.VALIDATING, LoginStatus.PERSISTED} | TERMINAL,
    LoginStatus.VERIFICATION: {LoginStatus.WAITING, LoginStatus.VALIDATING, LoginStatus.PERSISTED} | TERMINAL,
    LoginStatus.VALIDATING: {LoginStatus.PERSISTED, LoginStatus.ERROR},
    LoginStatus.PERSISTED: {LoginStatus.CONFIRMED, LoginStatus.ERROR},
}


def set_status(task_id, status, **details):
    state = runtime.login_tasks[task_id]
    previous = state["status"]
    if previous != status and status not in _TRANSITIONS.get(previous, ()):
        raise RuntimeError(f"Invalid login transition: {previous} -> {status}")
    state.update(status=status, **details)


@dataclass(frozen=True)
class RemoteInteraction:
    page_ready: Callable[[Page], None]
    finished: Callable[[dict], None]


@dataclass
class LoginTask:
    id: str
    runner: asyncio.Task
    remote: bool
    account_id: int | None
    admission: asyncio.Event = field(default_factory=asyncio.Event)
    deadline: float = 0
    expiry: asyncio.TimerHandle | None = None
    cancelling: bool = False
    browser_key: str | int | None = None

    @property
    def cancellable(self):
        return not self.cancelling and not self.runner.done() and self.state.get("status") in CANCELLABLE

    @property
    def state(self):
        return runtime.login_tasks.get(self.id, {})

    @property
    def remaining_seconds(self):
        return max(0, int(self.deadline - self.runner.get_loop().time()))

    def expire_after(self, seconds):
        if self.expiry is not None:
            self.expiry.cancel()
        loop = self.runner.get_loop()
        self.deadline = loop.time() + seconds
        self.expiry = loop.call_at(self.deadline, lambda: asyncio.create_task(self.cancel()))

    async def cancel(self):
        if self.cancellable:
            self.cancelling = True
            self.runner.cancel()
        if self.cancelling:
            await asyncio.gather(asyncio.shield(self.runner), return_exceptions=True)


# Admission and resource ownership are process-local, like BrowserManager.
running: dict[str, LoginTask] = {}
_stopping = False
_merging_accounts: set[int] = set()
_QUEUE_TIMEOUT = 600
_REMOTE_TIMEOUT = 360
_LOCAL_TIMEOUT = 420
_RESULT_TTL = 360
_log = logging.getLogger(__name__)


def _limits():
    engine = getattr(runtime.cfg, "engine", None)
    concurrency = getattr(engine, "interactive_login_concurrency", 2)
    maximum = getattr(engine, "max_live_contexts", 6)
    return min(concurrency, max(1, maximum)), getattr(engine, "interactive_login_queue_size", 20)


def _dispatch():
    if _stopping:
        return
    slots, _ = _limits()
    admitted = [task for task in running.values() if task.admission.is_set()]
    free = slots - len(admitted)
    local_busy = any(not task.remote for task in admitted)
    position = 0
    for task in running.values():
        if task.admission.is_set() or task.cancelling or task.runner.done():
            continue
        if free > 0 and (task.remote or not local_busy):
            set_status(task.id, LoginStatus.OPENING, queue_position=None)
            task.expire_after(_REMOTE_TIMEOUT if task.remote else _LOCAL_TIMEOUT)
            task.admission.set()
            free -= 1
            local_busy |= not task.remote
        else:
            position += 1
            task.state["queue_position"] = position


def account_login_pending(account_id: int, *, excluding: str = "") -> bool:
    return account_id in _merging_accounts or any(
        task.id != excluding and (task.account_id == account_id or task.state.get("account_id") == account_id)
        for task in running.values()
    )


async def wait_for_finished_account_logins(account_ids, task_id):
    """Wait for terminal jobs to release their contexts before merging."""
    finished = [
        asyncio.shield(task.runner)
        for task in running.values()
        if task.id != task_id and task.state.get("status") in TERMINAL
        and (task.account_id in account_ids or task.state.get("account_id") in account_ids)
    ]
    if finished:
        await asyncio.gather(*finished, return_exceptions=True)


@contextmanager
def reserve_merge_accounts(account_ids, task_id):
    """Prevent new operations during the awaited browser cleanup before a merge."""
    reserved = not any(account_login_pending(account_id, excluding=task_id) for account_id in account_ids)
    if reserved:
        _merging_accounts.update(account_ids)
    try:
        yield reserved
    finally:
        if reserved:
            _merging_accounts.difference_update(account_ids)


async def shutdown_logins():
    global _stopping
    _stopping = True
    try:
        tasks = [task.runner for task in running.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        _stopping = False


async def start_login(*, platform, creator, hint, account_id=None,
                      interaction=None, before_start=None, **options):
    from app.services import login_flows, login_sessions

    if _stopping:
        raise HTTPException(503, "服务正在停止")
    if account_id in _merging_accounts:
        raise HTTPException(409, "该账号正在合并，请稍后再发起扫码")
    remote = interaction is not None
    reused = login_sessions.reuse_or_reject_login(platform, creator, account_id, remote=remote)
    if reused is not None:
        return reused, None
    slots, queue_size = _limits()
    active = [task for task in running.values() if task.admission.is_set()]
    eligible = len(active) < slots and (remote or all(task.remote for task in active))
    if not eligible and len(running) - len(active) >= queue_size:
        raise HTTPException(429, "扫码登录队列已满，请稍后再试")

    task_id = uuid.uuid4().hex
    runtime.login_tasks[task_id] = login_sessions._login_task_state(
        status=LoginStatus.QUEUED, platform=platform, creator=creator, account_id=account_id)

    async def run():
        await task.admission.wait()
        async with AsyncExitStack() as locks:
            # Human interaction has a dedicated budget. Do not hold the engine's
            # scan or shared network-exit semaphore while waiting for a scan.
            lock_for = getattr(runtime.browser, "lock_for", None)
            if account_id is not None and callable(lock_for):
                await locks.enter_async_context(lock_for(f"acc:{account_id}"))
            if before_start is not None:
                before_start()
            await login_flows._run_login(
                task_id, creator=creator, platform=platform, account_id=account_id,
                interaction=interaction, **options,
            )

    task = LoginTask(task_id, asyncio.create_task(run()), remote, account_id)
    running[task_id] = task

    def finish(completed):
        try:
            if task.expiry is not None:
                task.expiry.cancel()
            if completed.cancelled():
                task.state["status"] = LoginStatus.EXPIRED
            elif (error := completed.exception()) is not None:
                _log.error("扫码任务执行失败 [%s]", task_id, exc_info=error)
                detail = error.detail if isinstance(error, HTTPException) else "扫码任务执行失败"
                task.state.update(status=LoginStatus.ERROR, error=detail)
            if interaction:
                interaction.finished(task.state)
            else:
                completed.get_loop().call_later(_RESULT_TTL, runtime.login_tasks.pop, task_id, None)
        finally:
            running.pop(task_id, None)
            _dispatch()

    task.runner.add_done_callback(finish)
    task.expire_after(_QUEUE_TIMEOUT)
    _dispatch()
    status = task.state["status"]
    return {
        "task_id": task_id, "status": status,
        "hint": "扫码任务已排队，轮到后会自动打开登录页" if status == LoginStatus.QUEUED else hint,
        "queue_position": task.state.get("queue_position"),
    }, task
