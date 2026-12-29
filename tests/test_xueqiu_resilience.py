from __future__ import annotations

import unittest
import tempfile
from pathlib import Path
from unittest import mock

import xueqiu_archive as xueqiu


class XueqiuResilienceTests(unittest.TestCase):
    @staticmethod
    def post(post_id: str, created_at: str) -> xueqiu.XueqiuPost:
        return xueqiu.XueqiuPost(
            platform="xueqiu",
            post_id=post_id,
            user_id="123",
            screen_name="测试",
            created_at=created_at,
            created_at_iso=created_at,
            text=f"动态 {post_id}",
            url=f"https://xueqiu.com/123/{post_id}",
            source="雪球",
            reposts_count=0,
            comments_count=0,
            attitudes_count=0,
            symbols=[],
            is_repost=False,
            raw_title="",
        )

    def test_fetch_page_stops_after_auth_failure(self) -> None:
        account = xueqiu.XueqiuAccount(user_id="123", screen_name="测试")
        auth_error = xueqiu.XueqiuCrawlerError(
            "雪球接口错误 400016: 请刷新页面或者重新登录帐号后再试"
        )
        with mock.patch.object(xueqiu, "fetch_json", side_effect=auth_error) as fetch:
            with self.assertRaisesRegex(xueqiu.XueqiuCrawlerError, "登录态失效"):
                xueqiu.fetch_page(account, 1, 20, "xq_a_token=expired", 2)
        self.assertEqual(fetch.call_count, 1)

    def test_fetch_page_keeps_endpoint_fallback_for_non_auth_error(self) -> None:
        account = xueqiu.XueqiuAccount(user_id="123", screen_name="测试")
        responses = [
            xueqiu.XueqiuCrawlerError("雪球返回 HTTP 404"),
            {"list": [{"id": 99, "text": "有效动态", "created_at": 1_700_000_000_000}]},
        ]
        with mock.patch.object(xueqiu, "fetch_json", side_effect=responses) as fetch:
            posts = xueqiu.fetch_page(account, 1, 20, "xq_a_token=current", 2)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual([post.post_id for post in posts], ["99"])

    def test_delivery_exception_does_not_abort_remaining_posts(self) -> None:
        account = xueqiu.XueqiuAccount(user_id="123", screen_name="测试")
        posts = [self.post("newer", "2026-08-20T12:00:00+08:00"), self.post("older", "2026-08-20T11:00:00+08:00")]
        config = {
            "auto_send_enabled": True,
            "auto_send_after": "2026-08-20T00:00:00+08:00",
            "app_id": "app",
            "app_secret": "secret",
            "receiver_id": "receiver",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            markdown = Path(temp_dir) / "archive.md"
            with mock.patch.object(
                xueqiu,
                "build_feishu_notification_payload",
                return_value={"title": "通知", "content": "正文", "push_relevant": True},
            ), mock.patch.object(
                xueqiu,
                "send_feishu_notification",
                side_effect=[RuntimeError("read timed out"), None],
            ) as send:
                sent_count, error = xueqiu.auto_send_feishu(
                    account, markdown, posts, posts, config, {}, 1
                )
            self.assertEqual(send.call_count, 2)
            self.assertEqual(sent_count, 1)
            self.assertIn("newer", error or "")
            state = xueqiu.load_json_object(xueqiu.auto_feishu_sent_path(markdown))
            self.assertIn("older", state["sent_post_ids"])
            self.assertEqual(state["failed_posts"]["newer"]["attempts"], 1)

    def test_pending_queue_keeps_only_unhandled_posts(self) -> None:
        account = xueqiu.XueqiuAccount(user_id="123", screen_name="测试")
        posts = [self.post("sent", "2026-08-20T12:00:00+08:00"), self.post("pending", "2026-08-20T11:00:00+08:00")]
        with tempfile.TemporaryDirectory() as temp_dir:
            markdown = Path(temp_dir) / "archive.md"
            xueqiu.write_json(
                xueqiu.auto_feishu_sent_path(markdown),
                {"sent_post_ids": ["sent"], "filtered_post_ids": []},
            )
            remaining = xueqiu.unresolved_feishu_posts(
                markdown, posts, {"auto_send_enabled": True}
            )
            self.assertEqual([post.post_id for post in remaining], ["pending"])
            queue_path = xueqiu.pending_feishu_posts_path(markdown)
            xueqiu.write_post_queue(queue_path, account, remaining)
            self.assertEqual([post.post_id for post in xueqiu.load_post_queue(queue_path)], ["pending"])


if __name__ == "__main__":
    unittest.main()
