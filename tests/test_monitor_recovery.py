"""End-to-end regression cases with temporary archives and fake delivery."""
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import weibo_archive as weibo
import xueqiu_archive as snow
from index_valuation import email_delivery as mail
from index_valuation.signals import _signal_transitions
from social_common import merge_monitor_status
from weibo_latest import WeiboPost


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.account = snow.XueqiuAccount(user_id="123", screen_name="测试")

    def post(self, number):
        return snow.row_to_post(dict(id=number, text="测试", created_at=1700000000000 + number * 1000), self.account)

    def test_rename_keeps_legacy_archive_and_rejects_conflicting_ledgers(self):
        old = self.root / "旧昵称_123"
        old.mkdir()
        checkpoint = old / "旧昵称_微博历史博文.jsonl"
        checkpoint.touch()
        renamed = weibo.AccountConfig(uid="123", screen_name="新昵称")
        self.assertEqual(weibo.account_paths(renamed, self.root)[1], checkpoint)
        self.assertNotEqual(snow.account_paths(self.account, self.root)[0], old)
        other = self.root / "另一个_123"
        other.mkdir()
        (other / "delivery_outbox.json").touch()
        with self.assertRaises(ValueError):
            weibo.account_paths(renamed, self.root)

    def test_stale_platform_is_isolated(self):
        for name in ("old", "current"):
            (self.root / name).write_text(json.dumps(dict(run_id=name, accounts=[dict(ok=True)])))
        path = self.root / "merged"
        self.assertFalse(merge_monitor_status(path, "current", [
            ("weibo", self.root / "old", 1), ("xueqiu", self.root / "current", 0)]))
        rows = json.loads(path.read_text())["accounts"]
        self.assertFalse(rows[0]["fetch_ok"])
        self.assertTrue(rows[1]["ok"])

    def test_nested_rows_and_unrecognized_shapes(self):
        nested = {"data": {"statuses": [{"data": json.dumps({"id": 7, "text": "原文"})}]}}
        with patch.object(snow, "fetch_json", return_value=nested):
            self.assertEqual(snow.fetch_page(self.account, 1, 20, None, 1)[0].post_id, "7")
        for malformed in ({"list": [{"data": "bad"}]}, {"wrong": []}, {"list": [None]}):
            with patch.object(snow, "fetch_json", return_value=malformed):
                with self.assertRaises(snow.XueqiuCrawlerError):
                    snow.fetch_page(self.account, 1, 20, None, 1)

    def test_bounded_restart_with_new_head_delivers_each_post_once(self):
        folder, checkpoint, markdown, _, _ = snow.account_paths(self.account, self.root)
        folder.mkdir()
        snow.write_checkpoint(checkpoint, [self.post(1)])
        latest = 12
        pages = []

        def fetch(account, page, *args):
            pages.append(page)
            return [self.post(latest - page + 1)]

        config = dict(auto_send_enabled=True, auto_send_after="2023-01-01T00:00:00+00:00",
                      app_id="id", app_secret="secret", receiver_id="receiver")
        def run():
            return snow.run_one_account(self.account, self.root, None, {}, config, max_pages=2,
                                        count=1, timeout=1, delay=0, chrome_cookie_fallback=False)

        with patch.object(snow, "warm_up_xueqiu_session"), patch.object(snow, "fetch_page", side_effect=fetch), \
                patch.object(snow, "build_feishu_notification_payload", return_value=dict(
                    title="标题", content="正文", push_relevant=True)), \
                patch.object(snow, "send_feishu_notification", return_value={}) as send:
            first = run()
            self.assertFalse(first["fetch_ok"])
            self.assertEqual(first["backfill_page"], 8)
            self.assertEqual(send.call_count, 8)
            latest = 13
            pages.clear()
            self.assertTrue(run()["fetch_ok"])
            self.assertEqual(pages[:3], [1, 2, 9])
            self.assertEqual(send.call_count, 12)
            self.assertEqual(len(snow.load_checkpoint(checkpoint)), 13)
            self.assertFalse((folder / "timeline_scan.json").exists())
            self.assertTrue(run()["fetch_ok"])
            self.assertEqual(send.call_count, 12)
            self.assertEqual(snow._delivery_outbox(self.account, markdown).health(delivery_enabled=True)["pending_count"], 0)

    def test_weibo_extends_scan_past_pinned_post_to_prior_checkpoint(self):
        account = weibo.AccountConfig(uid="123", screen_name="测试")
        folder, checkpoint, output, _, _ = weibo.account_paths(account, self.root)
        folder.mkdir()
        def base(n, pinned=False):
            return WeiboPost(str(n), str(n), "123", "测试", "", self.post(n).created_at_iso,
                             "微博", "正文", "https://weibo.com/123/" + str(n), 0, 0, 0, pinned)
        weibo.append_checkpoint(checkpoint, weibo.archive_from_card({}, base(1), None, "123", None, 1))
        pages = [{"data": {"cards": [{"post": base(1, True)}, {"post": base(n)}]}} for n in (5, 4, 3, 2, 1)]
        with patch.object(weibo, "setup_opener"), patch.object(
                weibo, "fetch_timeline_page_with_strategies", side_effect=pages), patch.object(
                weibo, "card_to_post", side_effect=lambda row, uid: row["post"]), patch.object(
                weibo, "archive_from_card", side_effect=lambda card, post, *args: weibo.ArchivePost(
                    **vars(post), is_repost=False, retweeted_text="", pics_count=0)):
            result = weibo.run_one_account(account, cookie=None, checkpoint=checkpoint, output=output,
                cookie_jar=None, timeout=1, delay=0, max_pages=2, stop_after_pages_without_new=1,
                from_checkpoint=False, feishu_config={}, deepseek_config={})
        self.assertTrue(result["fetch_ok"])
        self.assertEqual(result["new_posts"], 4)
        self.assertEqual(len(weibo.load_checkpoint(checkpoint)), 5)

    def test_partial_page_never_becomes_fetch_success(self):
        folder, checkpoint, _, _, _ = snow.account_paths(self.account, self.root)
        folder.mkdir()
        snow.write_checkpoint(checkpoint, [self.post(1)])
        with patch.object(snow, "warm_up_xueqiu_session"), patch.object(
                snow, "fetch_page", side_effect=[[self.post(3)], snow.XueqiuCrawlerError("断网")]):
            result = snow.run_one_account(self.account, self.root, None, {}, {}, max_pages=2,
                                          count=1, timeout=1, delay=0, chrome_cookie_fallback=False)
        self.assertTrue(result["partial"])
        self.assertFalse(result["fetch_ok"])
        self.assertEqual(set(snow.load_checkpoint(checkpoint)), {"1", "3"})

    def test_missing_signal_resumes_without_false_invalidation(self):
        day = dt.date(2026, 10, 1)
        item = dict(index_id="US", name="测试", is_candidate=True, is_strong_attention=True)
        for inputs, expected in (([item], "new"), ([], "suspended"), ([], "suspended"),
                                 ([item], "continued"), ([dict(item, is_strong_attention=False)], "invalidated")):
            result = _signal_transitions(day.isoformat(), inputs, self.root)
            self.assertEqual(len(result[expected]), 1)
            (self.root / "signal_state.json").write_text(json.dumps(result["state"]))
            day += dt.timedelta(days=1)

    def test_retry_after_restart_respects_expiry_and_uncertainty(self):
        path = self.root / "index_valuation_email_state.json"
        config = dict(enabled=True, transport="smtp", sender="me@example.org", recipient="user@example.org")
        transport = Mock()
        transport.send.side_effect = [mail.SMTPDeliveryError("offline"), mail.SMTPDeliveryError("offline"),
                                      mail.SMTPDeliveryError("unknown", uncertain=True), "accepted"]
        now = dt.datetime(2026, 12, 1, 12, tzinfo=dt.timezone.utc)
        with patch.object(mail, "_now", return_value=now) as clock:
            for slot, expiry in (("evening", None), ("failure-evening", (now + dt.timedelta(minutes=1)).isoformat()),
                                 ("failure-morning", None)):
                self.assertEqual(mail.deliver(path, config, "2026-12-01", slot, slot, "frozen",
                                              expiry, transport), 1)
            factory = Mock(return_value=transport)
            mail.recover_scheduled(path, config, factory)
            factory.assert_not_called()
            clock.return_value += dt.timedelta(minutes=6)
            mail.recover_scheduled(path, dict(config, auto_send_enabled=False), factory)
            mail.recover_scheduled(path, dict(config, recipient="other@example.org"), factory)
            factory.assert_not_called()
            mail.recover_scheduled(path, config, factory)
            mail.recover_scheduled(path, config, factory)
        self.assertEqual(transport.send.call_count, 4)
        self.assertEqual(transport.send.call_args_list[0], transport.send.call_args_list[-1])
        ledger = json.loads(path.read_text())["outbox"]
        self.assertEqual(ledger["2026-12-01:evening"]["state"], "sent")
        self.assertEqual(ledger["2026-12-01:failure-evening"]["state"], "expired")
        self.assertEqual(ledger["2026-12-01:failure-morning"]["state"], "delivery_unknown")
