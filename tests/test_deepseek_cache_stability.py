from __future__ import annotations

import tempfile
import json
import unittest
from pathlib import Path
from unittest import mock

import weibo_archive as weibo
import xueqiu_archive as xueqiu


def weibo_post(post_id: str, text: str, created_at: str) -> weibo.ArchivePost:
    return weibo.ArchivePost(
        post_id=post_id,
        bid=post_id,
        user_id="100",
        screen_name="测试账号",
        created_at=created_at,
        created_at_iso=created_at,
        source="",
        text=text,
        url=f"https://weibo.com/100/{post_id}",
        reposts_count=1,
        comments_count=2,
        attitudes_count=3,
        is_pinned=False,
        is_repost=False,
        retweeted_text="",
        pics_count=0,
    )


def xueqiu_post(post_id: str, text: str, created_at: str) -> xueqiu.XueqiuPost:
    return xueqiu.XueqiuPost(
        platform="xueqiu",
        post_id=post_id,
        user_id="200",
        screen_name="雪球测试",
        created_at=created_at,
        created_at_iso=created_at,
        text=text,
        url=f"https://xueqiu.com/200/{post_id}",
        source="",
        reposts_count=1,
        comments_count=2,
        attitudes_count=3,
        symbols=[],
        is_repost=False,
        raw_title="",
    )


class DeepSeekCacheStabilityTests(unittest.TestCase):
    def test_default_flash_request_preserves_mode_and_output_cap(self) -> None:
        raw = {"choices": [{"finish_reason": "stop", "message": {"content": '{"ok":true}'}}]}
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(raw).encode()
        with tempfile.TemporaryDirectory() as directory:
            config = {"enabled": True, "api_key": "test", "max_tokens": 3000,
                      "social_usage_state_path": str(Path(directory) / "usage.json")}
            with mock.patch.object(weibo.urllib.request, "urlopen", return_value=response) as network:
                result = weibo.call_deepseek_json(config, [{"role": "user", "content": "JSON"}],
                                                  max_tokens=650, purpose="weibo_latest")
                payload = json.loads(network.call_args.args[0].data)
                self.assertEqual(payload["model"], "deepseek-flash")
                self.assertEqual(payload["thinking"], {"type": "disabled"})
                self.assertNotIn("reasoning_effort", payload)
                self.assertEqual(payload["max_tokens"], 650)
                self.assertEqual(result["model"], "deepseek-flash")
                weibo.call_deepseek_text(config, [{"role": "user", "content": "summary"}],
                                         max_tokens=1200, purpose="index_top5_daily")
                payload = json.loads(network.call_args.args[0].data)
                self.assertEqual(payload["model"], "deepseek-flash")
                self.assertEqual(payload["thinking"], {"type": "enabled"})
                self.assertEqual(payload["reasoning_effort"], "max")
                self.assertEqual(payload["max_tokens"], 1200)

    def test_model_switch_invalidates_content_cache_without_touching_history(self) -> None:
        posts = [weibo_post("one", "公开测试", "2026-10-09T00:00:00+08:00")]
        old = weibo.deepseek_recent_cache_key(posts, "100", {"model": "deepseek-v4-flash"})
        new = weibo.deepseek_recent_cache_key(posts, "100", {"model": "deepseek-flash"})
        self.assertNotEqual(old, new)
        self.assertEqual(new, weibo.deepseek_recent_cache_key(posts, "100", {}))

    def test_social_daily_budget_stops_calls_before_500k(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            state = Path(raw_dir) / "usage.json"
            config = {"social_daily_token_budget": 1000, "social_usage_state_path": str(state)}
            messages = [{"role": "user", "content": "x" * 400}]
            self.assertTrue(weibo.deepseek_social_budget_allows(config, messages, 300, "weibo_latest"))
            self.assertFalse(weibo.deepseek_social_budget_allows(config, messages, 300, "xueqiu_latest"))
            # Non-social index commentary is governed separately and is not
            # allowed to consume or block the social-monitoring budget.
            self.assertTrue(weibo.deepseek_social_budget_allows(config, messages, 300, "index_top5_daily"))

    def test_append_ledger_preserves_every_existing_message(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            path = Path(raw_dir) / "ledger.json"
            first = weibo.deepseek_append_only_messages(
                path,
                "test:v2",
                [{"event_key": "post:1", "kind": "post", "text": "第一条"}],
                "2026-08-08",
            )
            second = weibo.deepseek_append_only_messages(
                path,
                "test:v2",
                [{"event_key": "post:2", "kind": "post", "text": "第二条"}],
                "2026-08-09",
            )
            self.assertEqual(second[: len(first)], first)
            self.assertEqual(len(second), len(first) + 2)

    def test_weibo_profile_is_pinned_after_first_write(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            output = Path(raw_dir) / "archive.md"
            first_posts = [weibo_post("1", "最初观点", "2026-01-01T08:00:00+08:00")]
            weibo.write_deepseek_stable_profile(output, first_posts, "weibo", "100", "测试账号")
            before = weibo.deepseek_stable_profile_path(output).read_bytes()
            weibo.write_deepseek_stable_profile(
                output,
                [weibo_post("2", "后来观点", "2026-08-09T08:00:00+08:00")] + first_posts,
                "weibo",
                "100",
                "测试账号",
            )
            self.assertEqual(weibo.deepseek_stable_profile_path(output).read_bytes(), before)

    def test_xueqiu_profile_is_pinned_after_first_write(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            markdown = Path(raw_dir) / "archive.md"
            account = xueqiu.XueqiuAccount(user_id="200", screen_name="雪球测试")
            first_posts = [xueqiu_post("1", "最初观点", "2026-01-01T08:00:00+08:00")]
            xueqiu.write_deepseek_stable_profile(markdown, first_posts, account)
            before = xueqiu.deepseek_stable_profile_path(markdown).read_bytes()
            xueqiu.write_deepseek_stable_profile(
                markdown,
                [xueqiu_post("2", "后来观点", "2026-08-09T08:00:00+08:00")] + first_posts,
                account,
            )
            self.assertEqual(xueqiu.deepseek_stable_profile_path(markdown).read_bytes(), before)

    def test_weibo_latest_keeps_one_bounded_current_event(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            output = Path(raw_dir) / "archive.md"
            history = [weibo_post("old", "长期看好产业升级", "2026-01-01T08:00:00+08:00")]
            weibo.write_deepseek_stable_profile(output, history, "weibo", "100", "测试账号")
            captured: list[list[dict[str, str]]] = []

            def fake_call(_config, messages, **_kwargs):
                captured.append(messages)
                return {"summary": "测试", "push_relevant": True, "targets": [{"target": "行业"}]}

            config = {"enabled": True, "api_key": "test", "model": "deepseek-flash"}
            account = weibo.AccountConfig(uid="100", screen_name="测试账号")
            with mock.patch.object(weibo, "call_deepseek_json", side_effect=fake_call):
                weibo.analyze_latest_post_with_deepseek(
                    account,
                    weibo_post("new-1", "第一条新观点", "2026-08-09T08:00:00+08:00"),
                    config,
                    history,
                    output,
                )
                weibo.analyze_latest_post_with_deepseek(
                    account,
                    weibo_post("new-2", "第二条新观点", "2026-08-09T09:00:00+08:00"),
                    config,
                    history,
                    output,
                )
            self.assertEqual(len(captured[1]), len(captured[0]))
            self.assertEqual(captured[1][:-1], captured[0][:-1])
            self.assertIn("new-1", captured[0][-1]["content"])
            self.assertNotIn("new-1", captured[1][-1]["content"])
            self.assertIn("new-2", captured[1][-1]["content"])

    def test_xueqiu_latest_keeps_one_bounded_current_event(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            markdown = Path(raw_dir) / "archive.md"
            history = [xueqiu_post("old", "长期关注制造业", "2026-01-01T08:00:00+08:00")]
            account = xueqiu.XueqiuAccount(user_id="200", screen_name="雪球测试")
            xueqiu.write_deepseek_stable_profile(markdown, history, account)
            captured: list[list[dict[str, str]]] = []

            def fake_call(_config, messages, **_kwargs):
                captured.append(messages)
                return {"summary": "测试", "push_relevant": True, "targets": [{"target": "推测：行业"}]}

            config = {"enabled": True, "api_key": "test", "model": "deepseek-flash"}
            with mock.patch.object(xueqiu, "call_deepseek_json", side_effect=fake_call):
                xueqiu.analyze_latest_post_with_deepseek(
                    account,
                    xueqiu_post("new-1", "第一条新观点", "2026-08-09T08:00:00+08:00"),
                    history,
                    markdown,
                    config,
                )
                xueqiu.analyze_latest_post_with_deepseek(
                    account,
                    xueqiu_post("new-2", "第二条新观点", "2026-08-09T09:00:00+08:00"),
                    history,
                    markdown,
                    config,
                )
            self.assertEqual(len(captured[1]), len(captured[0]))
            self.assertEqual(captured[1][:-1], captured[0][:-1])
            self.assertIn("new-1", captured[0][-1]["content"])
            self.assertNotIn("new-1", captured[1][-1]["content"])
            self.assertIn("new-2", captured[1][-1]["content"])

    def test_author_profile_and_claims_share_exact_prefix_without_duplicate_text(self) -> None:
        from datetime import datetime, timedelta, timezone
        from author_discovery.assessment import Evaluator
        from author_discovery.claim_verifier import extract_claims
        from author_discovery.sources import identity
        from author_discovery.storage import Store

        with tempfile.TemporaryDirectory() as raw_dir:
            store = Store(Path(raw_dir) / "discovery")
            author = identity("xueqiu", "888001", "缓存测试研究员")
            now_dt = datetime.now(timezone.utc)
            posts = [
                {
                    "author_key": author["key"],
                    "post_id": f"p{i}",
                    "created_at": (now_dt - timedelta(days=i + 1)).isoformat(),
                    "text": (
                        f"第{i}篇深度复盘：沪深300当前PE处于近10年历史低位，自由现金流回报率达到7.5%，"
                        f"结合行业产能周期与资本开支拐点，我们测算未来两年龙头企业ROE有望企稳回升至16%以上，"
                        f"同时需警惕海外利率高位反复与内需修复斜率低于预期的双重下行风险。"
                    ),
                    "url": f"https://xueqiu.com/888001/p{i}",
                    "is_repost": False,
                    "truncated": False,
                }
                for i in range(4)
            ]
            captured: list[tuple[str, list[dict[str, str]]]] = []

            def fake_call(_config, messages, **kwargs):
                purpose = kwargs.get("purpose", "")
                captured.append((purpose, messages))
                if purpose == "author_discovery_profile":
                    ref = [{"author_key": author["key"], "post_id": "p0", "span_id": "s0"}]
                    return {
                        "primary_domain": "equity_fundamental",
                        "invest_content_ratio": 0.9,
                        "domain_rejection_reason": "",
                        "rhetoric_red_flags": [],
                        "claims": [{"kind": "framework", "text": "沪深300估值偏低但需关注盈利兑现节奏", "citations": ref}],
                        "dimensions": {
                            d: {"level": "strong", "citations": ref}
                            for d in (
                                "framework", "reuse", "evidence", "revision",
                                "risk", "falsifiability", "data_grounding", "originality",
                            )
                        },
                    }
                return {"verifiable_claims": []}

            cfg = {"enabled": True, "api_key": "test", "model": "deepseek-flash"}
            ev = Evaluator(store, cfg, max_calls=10, max_tokens=200000, seconds=60, caller=fake_call)
            prof = ev.run(author, posts, stage="profile")
            self.assertEqual(prof["status"], "validated")
            extract_claims(author, posts, evaluator=ev, store=store)

            self.assertEqual([p for p, _ in captured], ["author_discovery_profile", "author_discovery_claims"])
            profile_msgs = captured[0][1]
            claims_msgs = captured[1][1]
            # Byte-identical [system, author_corpus] prefix so claims hits ~90%+ KV cache right after profile.
            self.assertEqual(len(profile_msgs), 3)
            self.assertEqual(len(claims_msgs), 3)
            self.assertEqual(profile_msgs[:2], claims_msgs[:2])
            # Deduplicated corpus: no duplicate raw "text" or "url" keys alongside evidence_spans.
            corpus_text = profile_msgs[1]["content"]
            self.assertIn('"evidence_spans":', corpus_text)
            self.assertNotIn('"text":', corpus_text)
            self.assertNotIn('"url":', corpus_text)

    def test_index_top5_system_prefix_is_identical_across_morning_and_evening(self) -> None:
        from index_valuation.signals import _deepseek_commentary

        with tempfile.TemporaryDirectory() as raw_dir:
            root = Path(raw_dir)
            cfg_path = root / "deepseek.json"
            cfg_path.write_text(json.dumps({"enabled": True, "api_key": "test", "model": "deepseek-flash"}))
            captured: list[list[dict[str, str]]] = []

            def fake_call(_config, messages, **_kwargs):
                captured.append(messages)
                return ""

            base_digest = {
                "report_date": "2026-12-12",
                "included_markets": ["US"],
                "market_trade_dates": {"US": "2026-12-11"},
                "market_collection_status": {
                    "US": {
                        "status": "ok",
                        "trade_date": "2026-12-11",
                        "success_count": 3,
                        "requested_count": 3,
                        "degraded": False,
                        "raw_attempts": [{"very_long_debug_blob": "x" * 2000}],
                    }
                },
                "primary_objective": "稳步增长",
                "top_opportunities": [],
                "new_strong_attention": [],
                "invalidated_signals": [],
            }
            morning_digest = dict(base_digest, scope_label="美股早间版")
            evening_digest = dict(base_digest, scope_label="全市场版", included_markets=["US", "CN"])
            with mock.patch.object(weibo, "call_deepseek_text", side_effect=fake_call):
                _deepseek_commentary(morning_digest, root, str(cfg_path))
                _deepseek_commentary(evening_digest, root, str(cfg_path))
            self.assertEqual(len(captured), 2)
            # System prefix must be 100% identical across morning & evening slots.
            self.assertEqual(captured[0][:-1], captured[1][:-1])
            # Bloated debug blobs stripped from market_collection_status.
            self.assertNotIn("very_long_debug_blob", captured[0][-1]["content"])


if __name__ == "__main__":
    unittest.main()
