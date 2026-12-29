from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import social_common
import weibo_archive as weibo
import xueqiu_archive as xueqiu
from delivery_outbox import DeliveryOutbox, SENDING_STALE_SECONDS


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class RemediationPhase2Tests(unittest.TestCase):
    @staticmethod
    def _weibo_post(post_id: str, created_at_iso: str = "2026-11-20T12:00:00+08:00") -> weibo.ArchivePost:
        return weibo.ArchivePost(
            post_id=post_id,
            bid=post_id,
            user_id="100",
            screen_name="测试账号",
            created_at=created_at_iso or "刚刚",
            created_at_iso=created_at_iso,
            source="微博",
            text=f"正文 {post_id}",
            url=f"https://weibo.com/100/{post_id}",
            reposts_count=0,
            comments_count=0,
            attitudes_count=0,
            is_pinned=False,
            is_repost=False,
            retweeted_text="",
            pics_count=0,
        )

    @staticmethod
    def _feishu_cfg() -> dict[str, object]:
        return {
            "auto_send_enabled": True,
            "auto_send_after": "2026-11-20T00:00:00+08:00",
            "app_id": "app",
            "app_secret": "secret",
            "receiver_id": "recv",
        }

    def test_malformed_outbox_item_is_isolated_and_uuid_is_passed(self) -> None:
        account = weibo.AccountConfig(uid="100", screen_name="测试账号")
        good_post = self._weibo_post("good1")
        with tempfile.TemporaryDirectory() as tmp:
            markdown = Path(tmp) / "archive.md"
            outbox = weibo._delivery_outbox(account, markdown)
            # Corrupt schema payload in outbox (missing required fields for ArchivePost)
            outbox.enqueue("bad1", {"post_id": "bad1", "unexpected": 1}, "2026-11-20T13:00:00+08:00")
            outbox.enqueue("good1", weibo.asdict(good_post), "2026-11-20T12:00:00+08:00")
            sent_uuids: list[str] = []

            def fake_send(cfg, title, content, timeout):
                sent_uuids.append(str(cfg.get("message_uuid") or ""))
                return {"message_id": "om_good"}

            payload = {"title": "通知", "content": "正文", "push_relevant": True}
            with mock.patch.object(weibo, "build_feishu_notification_payload", return_value=payload), \
                 mock.patch.object(weibo, "send_feishu_notification", side_effect=fake_send):
                res = weibo.auto_send_feishu(account, markdown, [], self._feishu_cfg(), 5, outbox=outbox)

            self.assertEqual(res.sent_count, 1)
            self.assertEqual(res.retryable_failed_count, 1)
            self.assertEqual(len(sent_uuids), 1)
            self.assertEqual(sent_uuids[0], social_common.make_feishu_message_uuid("weibo", "100", "good1"))
            items = outbox.snapshot()["items"]
            self.assertEqual(items["bad1"]["state"], "retryable_failed")
            self.assertEqual(items["good1"]["state"], "sent")
            self.assertEqual(items["good1"]["idempotency_key"], sent_uuids[0])

    def test_unparseable_and_z_timestamps_not_silently_dropped(self) -> None:
        z_post = self._weibo_post("p_z", "2026-11-20T05:00:00Z")
        naive_post = self._weibo_post("p_naive", "2026-11-20T12:00:00")
        rel_post = self._weibo_post("p_rel", "")
        cfg = self._feishu_cfg()
        self.assertTrue(weibo._delivery_is_eligible(z_post, cfg))
        self.assertTrue(weibo._delivery_is_eligible(naive_post, cfg))
        self.assertFalse(weibo._delivery_is_eligible(rel_post, cfg, allow_unparseable_fallback=False))
        self.assertTrue(weibo._delivery_is_eligible(rel_post, cfg, allow_unparseable_fallback=True))

    def test_corrupt_feishu_config_blocks_run_accounts_before_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            accounts_file = root / "accounts.json"
            accounts_file.write_text(json.dumps([{"uid": "100", "screen_name": "测试", "enabled": True}]), encoding="utf-8")
            bad_feishu = root / "feishu.json"
            bad_feishu.write_text("{broken json", encoding="utf-8")
            args = weibo.parse_args([
                "--accounts", str(accounts_file),
                "--output-dir", str(root / "out"),
                "--feishu-config", str(bad_feishu),
                "--status-file", str(root / "status.json"),
            ])
            with mock.patch.object(weibo, "run_one_account") as run_one:
                rc = weibo.run_accounts(args)
            self.assertEqual(rc, 1)
            run_one.assert_not_called()

    def test_outbox_stale_sending_recovery_and_manual_resolve_and_missing_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nested = Path(tmp) / "a" / "b" / "delivery_outbox.json"
            now_ref = [dt.datetime(2026, 11, 20, 12, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))]
            outbox = DeliveryOutbox(nested, platform="weibo", account_id="1", account_name="测试", now_fn=lambda: now_ref[0])
            # snapshot and ready_items must work even when parent dir does not exist yet
            self.assertEqual(outbox.ready_items(), [])
            self.assertEqual(outbox.snapshot()["items"], {})
            # Enqueue and mark sending with CURRENT live PID
            outbox.enqueue("p1", {"post_id": "p1"}, "2026-11-20T11:00:00+08:00")
            outbox.mark_sending("p1")
            # Immediately: live PID not stale -> 0 recovered
            self.assertEqual(outbox.recover_interrupted_sends(), 0)
            # Advance clock past SENDING_STALE_SECONDS -> recovered even though PID is alive
            now_ref[0] = now_ref[0] + dt.timedelta(seconds=SENDING_STALE_SECONDS + 10)
            self.assertEqual(outbox.recover_interrupted_sends(), 1)
            self.assertEqual(outbox.snapshot()["items"]["p1"]["state"], "delivery_unknown")
            # Manually resolve as sent -> health turns ok
            outbox.resolve_unknown("p1", "mark_sent", note="已核对飞书收到")
            health = outbox.health(delivery_enabled=True)
            self.assertTrue(health["delivery_ok"])
            self.assertEqual(health["pending_count"], 0)
            self.assertEqual(health["delivery_unknown_exhausted_count"], 0)

    def test_deepseek_fallback_cache_has_ttl_and_budget_refunds_on_failure(self) -> None:
        account = weibo.AccountConfig(uid="100", screen_name="测试账号")
        post = self._weibo_post("p_ds")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "archive.md"
            usage_path = root / "usage.json"
            cfg = {
                "enabled": True,
                "api_key": "test-key",
                "model": "deepseek-flash",
                "max_tokens": None,  # null max_tokens must not crash
                "social_daily_token_budget": 10_000,
                "social_usage_state_path": str(usage_path),
            }
            # 1. Request fails -> budget refunded & fallback cached with TTL
            with mock.patch.object(weibo.urllib.request, "urlopen", side_effect=OSError("network down")):
                res1 = weibo.analyze_latest_post_with_deepseek(account, post, cfg, [post], output=output)
            self.assertEqual(res1["provider"], "local_rules")
            usage = json.loads(usage_path.read_text(encoding="utf-8"))
            self.assertEqual(usage["reserved_tokens"], 0)

            cache_path = weibo.deepseek_latest_cache_path(output, post.post_id)
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertTrue(cache.get("is_fallback"))
            # Expire fallback TTL manually -> next call should re-invoke DeepSeek
            cache["fallback_expires_at"] = "2020-01-01T00:00:00+08:00"
            cache_path.write_text(json.dumps(cache), encoding="utf-8")

            with mock.patch.object(
                weibo,
                "call_deepseek_json",
                return_value={"summary": "AI分析", "push_relevant": True, "targets": [{"target": "科技"}]},
            ) as ds_call:
                res2 = weibo.analyze_latest_post_with_deepseek(account, post, cfg, [post], output=output)
            self.assertEqual(ds_call.call_count, 1)
            self.assertEqual(res2["provider"], "deepseek")

    def test_cookie_sanitization_and_env_update(self) -> None:
        self.assertEqual(social_common.sanitize_cookie_value("abc\ndef"), "")
        self.assertEqual(social_common.sanitize_cookie_value("中文"), "")
        self.assertEqual(social_common.sanitize_cookie_value("SUB=123"), "SUB=123")
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text("export WEIBO_COOKIE='old'\nOTHER=1\n", encoding="utf-8")
            social_common.update_env_value(env_path, "WEIBO_COOKIE", "a='b'; c=1")
            text = env_path.read_text(encoding="utf-8")
            self.assertNotIn("export WEIBO_COOKIE=", text)
            self.assertIn("OTHER=1", text)
            self.assertEqual(text.count("WEIBO_COOKIE="), 1)
            with self.assertRaises(ValueError):
                social_common.update_env_value(env_path, "WEIBO_COOKIE", "bad\nline")

    def test_service_script_stop_and_install_safety(self) -> None:
        script = (PROJECT_ROOT / "weibo_archive_service.sh").read_text(encoding="utf-8")
        # stop must not re-bootstrap or re-enable jobs
        stop_block = script.split("  stop)\n", 1)[1].split("  restart)\n", 1)[0]
        self.assertNotIn("launchctl bootstrap", stop_block)
        self.assertNotIn("launchctl enable", stop_block)
        # Must manage discovery evening plist and social_common.py
        self.assertIn("org.investmentintelligence.author.discovery.evening", script)
        self.assertIn("social_common.py", script)
        # Must not unconditionally overwrite schedule_config.json
        self.assertIn('[[ -f "$service_dir/schedule_config.json" ]] ||', script)
        # Must not blindly overwrite legacy root cookies/archives
        self.assertNotIn("示例账号_微博历史博文.jsonl", script)


if __name__ == "__main__":
    unittest.main()
