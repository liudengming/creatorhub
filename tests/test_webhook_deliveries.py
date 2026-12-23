import json
import unittest
from unittest.mock import patch

import httpx
from sqlmodel import Session, SQLModel, create_engine, select

from app import event_center as events
from app.api import notifications as api
from app.models import WebhookDelivery, WebhookSubscription


class DeliveryHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = create_engine("sqlite://")
        self.addCleanup(self.db.dispose)
        SQLModel.metadata.create_all(self.db)
        for module in (events, api):
            sessions = patch.object(module, "get_session", side_effect=lambda: Session(self.db))
            sessions.start()
            self.addCleanup(sessions.stop)
        with Session(self.db) as s:
            for name in ("first", "second"):
                s.add(WebhookSubscription(
                    name=name, url=f"https://{name}.example.org/private-path-token?key=hidden-query",
                    secret="hidden-secret", headers_json='{"X-Token":"hidden-header"}', event_types='["*"]',
                ))
            event = events.enqueue_event(s, "publish.completed", {"test": True}, aggregate_id="work-1")
            s.commit()
            self.event_id = event.id

    async def test_per_attempt_history_and_cleanup(self):
        async def reply(self, url, **kwargs):
            if "second" in url:
                return httpx.Response(503, text="hidden-secret hidden-header " + url)
            return httpx.Response(200, text="accepted")

        with patch.object(httpx.AsyncClient, "post", reply):
            result = await events.dispatch_event(self.event_id)
            self.assertEqual(result["status"], "partial")
            await api.update_webhook(1, api.WebhookSubscriptionUpdate(name="renamed"))
            await events.dispatch_event(self.event_id)
        rows = await api.list_webhook_deliveries(event_id=self.event_id)
        self.assertEqual(len(rows), 4)
        self.assertEqual({row["attempt"] for row in rows}, {1, 2})
        self.assertNotIn("hidden-", json.dumps(rows))
        self.assertNotIn("private-path-token", json.dumps(rows))
        failed = await api.list_webhook_deliveries(status="failed", subscription_id=2)
        self.assertEqual([r["status_code"] for r in failed], [503, 503])
        self.assertEqual(failed[0]["destination"], "https://second.example.org")
        ok = await api.list_webhook_deliveries(status="ok")
        self.assertEqual([r["subscription_name"] for r in ok], ["renamed", "first"])
        self.assertEqual(ok[0]["response_preview"], "accepted")
        self.assertEqual(len(await api.list_webhook_events(event_id=self.event_id)), 1)
        await api.clear_webhook_events("all")
        with Session(self.db) as s:
            self.assertFalse(s.exec(select(WebhookDelivery)).all())

    async def test_network_failures_and_auto_prune(self):
        with patch.object(httpx.AsyncClient, "post", side_effect=httpx.ConnectError("offline")):
            await events.dispatch_event(self.event_id)
        rows = await api.list_webhook_deliveries()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(not r["ok"] and r["status_code"] == 0 and "offline" in r["error"] for r in rows))
        with patch.object(httpx.AsyncClient, "post", return_value=httpx.Response(204)):
            await events.dispatch_event(self.event_id)
        with Session(self.db) as s, patch.object(events, "MAX_WEBHOOK_EVENTS", 0):
            events._prune_old_events(s)
            self.assertFalse(s.exec(select(WebhookDelivery)).all())

    async def test_history_write_failure_does_not_requeue_success(self):
        with self.db.begin() as conn:
            conn.exec_driver_sql("""
                CREATE TRIGGER reject_delivery BEFORE INSERT ON webhookdelivery
                BEGIN SELECT RAISE(ABORT, 'history unavailable'); END
            """)
        with patch.object(httpx.AsyncClient, "post", return_value=httpx.Response(204)), self.assertLogs(
            "app.event_center", level="ERROR"
        ):
            await events.dispatch_event(self.event_id)
        event = (await api.list_webhook_events(event_id=self.event_id))[0]
        self.assertEqual(event["status"], "delivered")
        self.assertEqual(event["delivered_count"], 2)
        self.assertEqual(await api.list_webhook_deliveries(), [])
