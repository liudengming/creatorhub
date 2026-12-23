import unittest
from unittest.mock import patch

import httpx
from sqlmodel import Session, SQLModel, create_engine

from app.api import notifications as api
from app.db import _auto_migrate
from app.event_center import dispatch_event, enqueue_event


class WebhookTlsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = create_engine("sqlite://")
        self.addCleanup(self.db.dispose)

    def test_existing_subscription_defaults_to_verification(self):
        with self.db.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE webhooksubscription (id INTEGER PRIMARY KEY)")
            conn.exec_driver_sql("INSERT INTO webhooksubscription VALUES (1)")
        _auto_migrate(self.db)
        with self.db.connect() as conn:
            self.assertEqual(conn.exec_driver_sql("SELECT verify_ssl FROM webhooksubscription").scalar(), 1)

    async def test_draft_saved_test_and_broadcast(self):
        SQLModel.metadata.create_all(self.db)
        url = "https://example.org/hook"
        with (
            patch("app.api.notifications.get_session", side_effect=lambda: Session(self.db)),
            patch("app.event_center.get_session", side_effect=lambda: Session(self.db)),
            patch("httpx.AsyncClient") as client,
        ):
            client.return_value.__aenter__.return_value.post.return_value = httpx.Response(204)
            first = await api.create_webhook(api.WebhookSubscriptionIn(url=url))
            self.assertTrue(first["verify_ssl"])
            other = await api.create_webhook(api.WebhookSubscriptionIn(url=url + "2", verify_ssl=False))
            self.assertFalse(other["verify_ssl"])
            await api.test_draft_webhook(api.WebhookDraftTestIn(url=url, verify_ssl=False))
            self.assertFalse(client.call_args.kwargs["verify"])
            saved = await api.test_webhook(first["id"])
            self.assertTrue(saved["ok"])
            self.assertTrue(client.call_args.kwargs["verify"])
            await api.update_webhook(other["id"], api.WebhookSubscriptionUpdate(name="renamed"))
            await api.test_webhook(other["id"])
            self.assertFalse(client.call_args.kwargs["verify"])
            client.reset_mock()
            with Session(self.db) as session:
                event = enqueue_event(session, "example.changed", {})
                session.commit()
                event_id = event.id
            result = await dispatch_event(event_id)
            self.assertEqual(result["delivered"], 2)
            self.assertCountEqual([call.kwargs["verify"] for call in client.call_args_list], [True, False])
            updated = await api.update_webhook(other["id"], api.WebhookSubscriptionUpdate(verify_ssl=True))
            self.assertTrue(updated["verify_ssl"])
