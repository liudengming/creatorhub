import unittest
from unittest.mock import AsyncMock, patch

from app.browser.channels_fetcher import _fill_channels_short_links


class ChannelsShortLinkTests(unittest.IsolatedAsyncioTestCase):
    async def _run_batch(self, responses):
        template = {
            "url": "https://channels.weixin.qq.com/micro/content/cgi-bin/mmfinderassistant-bin/post/post_list",
        }
        posts = [{"objectId": str(i), "objectNonce": f"nonce-{i}"}
                 for i in range(1, len(responses) + 1)]
        with patch("app.browser.channels_fetcher._replay_post_in_frame",
                   new_callable=AsyncMock, side_effect=responses) as replay:
            await _fill_channels_short_links(None, template, posts, scene=40)
        return posts, replay.await_count

    async def test_item_errors_do_not_block_later_works(self):
        link = "https://weixin.qq.com/sph/test-link"
        posts, calls = await self._run_batch([
            {"ok": False, "status": 404},
            {},
            {"ok": True, "data": {"errCode": -1}},
            {"ok": True, "data": {"errCode": -1}},
            {"ok": True, "data": {"errCode": -1}},
            {"ok": True, "status": 201, "data": {"data": {"shortUrl": link}}},
        ])
        self.assertEqual(calls, 6)
        self.assertTrue(all("share_url" not in post for post in posts[:-1]))
        self.assertEqual(posts[-1]["share_url"], link)

    async def test_authentication_and_rate_limits_stop_batch(self):
        for status in (401, 403, 407, 429):
            with self.subTest(status=status):
                posts, calls = await self._run_batch([
                    {"ok": False, "status": status},
                    {"ok": True, "status": 201, "data": {}},
                ])
                self.assertEqual(calls, 1)
                self.assertTrue(all("share_url" not in post for post in posts))
