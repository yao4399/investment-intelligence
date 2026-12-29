from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import weibo_archive as weibo
import xueqiu_archive as xueqiu
from delivery_outbox import DeliveryOutbox, OutboxCorruptionError
from weibo_latest import WeiboPost


class DeliveryOutboxTests(unittest.TestCase):
    def outbox(self, root: Path) -> DeliveryOutbox:
        return DeliveryOutbox(
            root / "delivery_outbox.json",
            platform="weibo",
            account_id="1",
            account_name="测试",
        )

    def test_queue_survives_restart_and_success_is_not_repeated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = self.outbox(root)
            first.enqueue("p1", {"post_id": "p1"}, "2026-09-12T10:00:00+08:00")
            second = self.outbox(root)
            self.assertEqual([row["post_id"] for row in second.ready_items()], ["p1"])
            second.mark_sending("p1")
            second.mark_sent("p1", "om_123")
            third = self.outbox(root)
            self.assertEqual(third.ready_items(), [])
            self.assertEqual(third.snapshot()["items"]["p1"]["provider_message_id"], "om_123")

    def test_restart_after_send_started_becomes_delivery_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = self.outbox(root)
            first.enqueue("p1", {"post_id": "p1"}, "2026-09-12T10:00:00+08:00")
            first.mark_sending("p1")
            payload = json.loads(first.path.read_text(encoding="utf-8"))
            payload["items"]["p1"]["sender_pid"] = 999_999_999
            first.path.write_text(json.dumps(payload), encoding="utf-8")
            restarted = self.outbox(root)
            self.assertEqual(restarted.recover_interrupted_sends(), 1)
            item = restarted.snapshot()["items"]["p1"]
            self.assertEqual(item["state"], "delivery_unknown")
            self.assertTrue(item["possible_duplicate_on_retry"])
            self.assertEqual(restarted.ready_items(), [])

    def test_corruption_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "delivery_outbox.json").write_text("{broken", encoding="utf-8")
            with self.assertRaises(OutboxCorruptionError):
                self.outbox(root).enqueue("p1", {"post_id": "p1"}, None)


class WeiboDeliveryReliabilityTests(unittest.TestCase):
    @staticmethod
    def post(post_id: str, hour: int = 12) -> weibo.ArchivePost:
        timestamp = f"2026-09-12T{hour:02d}:00:00+08:00"
        return weibo.ArchivePost(
            post_id=post_id,
            bid=post_id,
            user_id="1",
            screen_name="测试",
            created_at=timestamp,
            created_at_iso=timestamp,
            source="微博",
            text=f"正文 {post_id}",
            url=f"https://weibo.com/1/{post_id}",
            reposts_count=0,
            comments_count=0,
            attitudes_count=0,
            is_pinned=False,
            is_repost=False,
            retweeted_text="",
            pics_count=0,
        )

    @staticmethod
    def config() -> dict[str, object]:
        return {
            "auto_send_enabled": True,
            "auto_send_after": "2026-09-12T00:00:00+08:00",
            "app_id": "app",
            "app_secret": "secret",
            "receiver_id": "receiver",
        }

    def test_nth_timeout_does_not_abort_following_messages(self) -> None:
        account = weibo.AccountConfig(uid="1", screen_name="测试")
        posts = [self.post("p3", 13), self.post("p2", 12), self.post("p1", 11)]
        payload = {"title": "通知", "content": "正文", "push_relevant": True}
        with tempfile.TemporaryDirectory() as directory:
            markdown = Path(directory) / "archive.md"
            timeout = weibo.FeishuDeliveryError("read timed out", delivery_unknown=True)
            with mock.patch.object(weibo, "build_feishu_notification_payload", return_value=payload), mock.patch.object(
                weibo,
                "send_feishu_notification",
                side_effect=[{"message_id": "1"}, timeout, {"message_id": "3"}],
            ) as send:
                result = weibo.auto_send_feishu(account, markdown, posts, self.config(), 1)
            self.assertEqual(send.call_count, 3)
            self.assertEqual(result.sent_count, 2)
            self.assertEqual(result.delivery_unknown_count, 1)
            states = weibo._delivery_outbox(account, markdown).snapshot()["items"]
            self.assertEqual(states["p2"]["state"], "delivery_unknown")
            self.assertEqual(states["p1"]["state"], "sent")

    def test_filter_failure_is_persisted_and_other_post_continues(self) -> None:
        account = weibo.AccountConfig(uid="1", screen_name="测试")
        posts = [self.post("bad", 13), self.post("good", 12)]
        with tempfile.TemporaryDirectory() as directory:
            markdown = Path(directory) / "archive.md"
            with mock.patch.object(
                weibo,
                "build_feishu_notification_payload",
                side_effect=[ValueError("filter model failed"), {"title": "t", "content": "c", "push_relevant": True}],
            ), mock.patch.object(weibo, "send_feishu_notification", return_value={"message_id": "ok"}):
                result = weibo.auto_send_feishu(account, markdown, posts, self.config(), 1)
            self.assertEqual(result.retryable_failed_count, 1)
            self.assertEqual(result.sent_count, 1)
            states = weibo._delivery_outbox(account, markdown).snapshot()["items"]
            self.assertEqual(states["bad"]["state"], "retryable_failed")
            self.assertEqual(states["good"]["state"], "sent")

    def test_outbox_callback_runs_before_checkpoint(self) -> None:
        base = WeiboPost(
            post_id="p1",
            bid="p1",
            user_id="1",
            screen_name="测试",
            created_at="刚刚",
            created_at_iso="2026-09-12T12:00:00+08:00",
            source="微博",
            text="正文",
            url="https://weibo.com/1/p1",
            reposts_count=0,
            comments_count=0,
            attitudes_count=0,
            is_pinned=False,
        )
        with tempfile.TemporaryDirectory() as directory:
            checkpoint = Path(directory) / "posts.jsonl"
            response = {"data": {"cards": [{}], "cardlistInfo": {"total": 1}}, "_strategy": "test"}
            with mock.patch.object(weibo, "setup_opener", return_value=mock.Mock()), mock.patch.object(
                weibo, "fetch_timeline_page_with_strategies", return_value=response
            ), mock.patch.object(weibo, "card_to_post", return_value=base), mock.patch.object(
                weibo, "archive_from_card", return_value=self.post("p1")
            ):
                with self.assertRaisesRegex(RuntimeError, "outbox unavailable"):
                    weibo.crawl_all_posts(
                        "1", None, checkpoint, 1, 0, 1, None, 0,
                        before_checkpoint=mock.Mock(side_effect=RuntimeError("outbox unavailable")),
                    )
            self.assertFalse(checkpoint.exists())

    def test_one_account_failure_does_not_stop_other_accounts(self) -> None:
        accounts = [weibo.AccountConfig(uid="1", screen_name="坏"), weibo.AccountConfig(uid="2", screen_name="好")]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = SimpleNamespace(
                accounts=str(root / "accounts.json"), output_dir=str(root / "output"),
                feishu_config=str(root / "feishu.json"), deepseek_config=str(root / "deepseek.json"),
                cookie=None, cookie_jar=None, timeout=1, delay=0, max_pages=1,
                stop_after_pages_without_new=1, from_checkpoint=False,
                chrome_cookie_fallback=False, account_delay=0,
                status_file=str(root / "status.json"),
            )
            success = {"ok": True, "posts": 1, "fetch_ok": True, "delivery_ok": True}
            with mock.patch.object(weibo, "load_accounts", return_value=accounts), mock.patch.object(
                weibo, "load_json_object", return_value={}
            ), mock.patch.object(weibo, "run_one_account", side_effect=[RuntimeError("foreign error"), success]):
                self.assertEqual(weibo.run_accounts(args), 1)
            rows = json.loads(Path(args.status_file).read_text(encoding="utf-8"))["accounts"]
            self.assertEqual(len(rows), 2)
            self.assertFalse(rows[0]["fetch_ok"])
            self.assertTrue(rows[1]["fetch_ok"])


class XueqiuDeliveryReliabilityTests(unittest.TestCase):
    @staticmethod
    def post() -> xueqiu.XueqiuPost:
        return xueqiu.XueqiuPost(
            platform="xueqiu", post_id="p1", user_id="1", screen_name="测试",
            created_at="2026-09-12T12:00:00+08:00", created_at_iso="2026-09-12T12:00:00+08:00",
            text="正文", url="https://xueqiu.com/1/p1", source="雪球", reposts_count=0,
            comments_count=0, attitudes_count=0, symbols=[], is_repost=False, raw_title="",
        )

    def test_feishu_unavailable_is_retained_for_retry(self) -> None:
        account = xueqiu.XueqiuAccount(user_id="1", screen_name="测试")
        post = self.post()
        config = {
            "auto_send_enabled": True, "auto_send_after": "2026-09-12T00:00:00+08:00",
            "app_id": "app", "app_secret": "secret", "receiver_id": "receiver",
        }
        with tempfile.TemporaryDirectory() as directory:
            markdown = Path(directory) / "archive.md"
            with mock.patch.object(xueqiu, "build_feishu_notification_payload", return_value={
                "title": "通知", "content": "正文", "push_relevant": True,
            }), mock.patch.object(xueqiu, "send_feishu_notification", None):
                result = xueqiu.auto_send_feishu(account, markdown, [post], [post], config, {}, 1)
            self.assertEqual(result.retryable_failed_count, 1)
            item = xueqiu._delivery_outbox(account, markdown).snapshot()["items"]["p1"]
            self.assertEqual(item["state"], "retryable_failed")

    def test_xueqiu_does_not_advance_checkpoint_when_outbox_write_fails(self) -> None:
        account = xueqiu.XueqiuAccount(user_id="1", screen_name="测试")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkpoint = xueqiu.account_paths(account, root)[1]
            with mock.patch.object(xueqiu, "warm_up_xueqiu_session"), mock.patch.object(
                xueqiu, "fetch_page", return_value=[self.post()]
            ), mock.patch.object(
                xueqiu, "_enqueue_xueqiu_delivery", side_effect=OSError("disk full")
            ):
                with self.assertRaisesRegex(OSError, "disk full"):
                    xueqiu.run_one_account(
                        account, root, None, {}, {
                            "auto_send_enabled": True,
                            "auto_send_after": "2026-09-12T00:00:00+08:00",
                        }, max_pages=1, count=20, timeout=1, delay=0,
                        chrome_cookie_fallback=False,
                    )
            self.assertFalse(checkpoint.exists())


if __name__ == "__main__":
    unittest.main()
