import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from app import runtime
from app.services import login_flows
from app.services import login_tasks as scheduler


class LoginSchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.started = asyncio.Queue()
        self.closed = []
        self.locks = {}
        self.config = SimpleNamespace(
            interactive_login_concurrency=2, interactive_login_queue_size=2, max_live_contexts=3,
        )
        browser = SimpleNamespace(lock_for=lambda key: self.locks.setdefault(key, asyncio.Lock()))
        patches = (
            patch.object(runtime, "browser", browser),
            patch.object(runtime, "cfg", SimpleNamespace(engine=self.config)),
            patch.object(runtime, "login_tasks", {}),
            patch.object(runtime, "open_browsers", {}),
            patch.object(login_flows, "_run_login", self.run_login),
        )
        for replacement in patches:
            replacement.start()
            self.addCleanup(replacement.stop)
        self.addAsyncCleanup(scheduler.shutdown_logins)

    async def run_login(self, task_id, *, account_id, **_):
        if account_id is not None:
            self.assertTrue(self.locks[f"acc:{account_id}"].locked())
        scheduler.set_status(task_id, scheduler.LoginStatus.WAITING)
        self.started.put_nowait(task_id)
        try:
            await asyncio.Future()
        finally:
            await asyncio.sleep(0)
            self.closed.append(task_id)

    async def start(self, account=None, *, remote=True, before_start=None):
        interaction = scheduler.RemoteInteraction(lambda page: None, lambda state: None) if remote else None
        return await scheduler.start_login(
            platform="xhs", creator=False, account_id=account, hint="test",
            interaction=interaction, before_start=before_start,
        )

    async def next_started(self):
        return await asyncio.wait_for(self.started.get(), timeout=1)

    async def test_parallel_accounts_queue_and_cancel(self):
        _, first = await self.start(10)
        _, second = await self.start()
        self.assertEqual({await self.next_started(), await self.next_started()}, {first.id, second.id})

        with self.assertRaises(HTTPException) as conflict:
            await self.start(10, remote=False)
        self.assertEqual(conflict.exception.status_code, 409)

        before = []
        queued, third = await self.start(11, remote=False, before_start=lambda: before.append(11))
        _, fourth = await self.start()
        self.assertEqual((queued["status"], queued["queue_position"]), ("queued", 1))
        self.assertEqual(fourth.state["queue_position"], 2)
        self.assertEqual(before, [])
        with self.assertRaises(HTTPException) as full:
            await self.start(12)
        self.assertEqual(full.exception.status_code, 429)

        await fourth.cancel()
        self.assertEqual(fourth.state["status"], "expired")
        self.assertNotIn(fourth.id, self.closed)
        await first.cancel()
        self.assertEqual(await self.next_started(), third.id)
        self.assertIn(first.id, self.closed)
        self.assertEqual(before, [11])

    async def test_local_lane_and_zero_queue(self):
        self.config.interactive_login_queue_size = 0
        _, local = await self.start(10, remote=False)
        self.assertEqual(await self.next_started(), local.id)
        with self.assertRaises(HTTPException) as full:
            await self.start(11, remote=False)
        self.assertEqual(full.exception.status_code, 429)
        _, remote = await self.start(11)
        self.assertEqual(await self.next_started(), remote.id)

    async def test_remote_deadline_restarts_at_admission_and_shutdown_releases(self):
        self.config.interactive_login_concurrency = 1
        _, first = await self.start(10)
        self.assertEqual(await self.next_started(), first.id)
        _, second = await self.start(11)
        self.assertGreater(second.remaining_seconds, 590)
        await first.cancel()
        self.assertEqual(await self.next_started(), second.id)
        self.assertGreater(second.remaining_seconds, 350)
        self.assertLessEqual(second.remaining_seconds, 360)
        await scheduler.shutdown_logins()
        self.assertFalse(scheduler.running)
        self.assertFalse(any(lock.locked() for lock in self.locks.values()))


if __name__ == "__main__":
    unittest.main()
