import os
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import update_index_valuation_daily
from scripts import send_index_valuation_digest
from scripts.build_runtime_manifest import build_manifest


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def publish_shards(command, kwargs, day='2026-08-17'):
    import pandas as pd
    from index_valuation.collection_reliability import checkpoint
    market = command[command.index('--market') + 1]
    identities = [command[i + 1] for i, v in enumerate(command) if v == '--only-index']
    with mock.patch.dict(os.environ, kwargs['env']):
        for identity in identities:
            checkpoint(market, identity, frame=pd.DataFrame({'trade_date': pd.to_datetime([day]),
                'index_id': [identity], 'market': [market], 'close': [100.0], 'total_return_close': [101.0]}))


def publish_report(command, root, day='2026-08-17'):
    market = command[command.index('--market') + 1]
    suffix = update_index_valuation_daily.REPORT_SUFFIX[market]
    ids = [command[i+1] for i, v in enumerate(command) if v == '--index-id']
    path = root / 'reports/index_valuation' / (day + '_' + suffix + '.json')
    path.write_text(json.dumps({'metadata': {'market': market, 'report_date': day},
                                'sectors': [{'index_id': identity} for identity in ids]}))


class IndexValuationShellRuntimeTests(unittest.TestCase):
    def test_service_installer_copies_python_updater_and_compactor(self):
        source = (PROJECT_ROOT / "weibo_archive_service.sh").read_text(encoding="utf-8")
        self.assertIn('scripts/update_index_valuation_daily.py', source)
        self.assertIn('scripts/compact_index_valuation_db.py', source)
        self.assertIn('scripts/build_runtime_manifest.py', source)
        self.assertIn('build_manifest.json', source)

    def test_runtime_manifest_is_stable_and_excludes_data_and_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "index_valuation").mkdir()
            (root / "index_valuation" / "module.py").write_text("x = 1\n")
            (root / "data").mkdir()
            (root / "data" / "secret.py").write_text("token = 'secret'\n")
            first = build_manifest(root)
            second = build_manifest(root)
            self.assertEqual(first["source_tree_sha256"], second["source_tree_sha256"])
            self.assertEqual([item["path"] for item in first["files"]], [
                "index_valuation/module.py"
            ])

    def test_social_runner_rotates_launchd_logs_with_bounded_tail(self):
        source = (PROJECT_ROOT / "run_weibo_archive_hourly.sh").read_text(encoding="utf-8")
        start = source.index("rotate_service_logs()")
        end = source.index("run_platform()", start)
        body = source[start:end]
        self.assertIn("8 * 1024 * 1024", body)
        self.assertIn("1024 * 1024", body)
        self.assertIn("atomic_write_bytes", body)
        self.assertIn("os.fsync", body)
        self.assertGreaterEqual(source.count("rotate_service_logs"), 2)

    def test_shell_delegates_to_bounded_market_updater(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "runtime"
            scripts = runtime / "scripts"
            scripts.mkdir(parents=True)
            update = scripts / "update_index_valuation_daily.sh"
            update.write_bytes(
                (PROJECT_ROOT / "scripts/update_index_valuation_daily.sh").read_bytes()
            )
            update.chmod(0o755)
            fake_python = root / "fake-python"
            calls = root / "calls"
            fake_python.write_text(
                "#!/bin/zsh\necho \"$*\" > \"$INDEX_VALUATION_TEST_CALLS\"\nexit 0\n",
                encoding="utf-8",
            )
            fake_python.chmod(0o755)
            env = os.environ.copy()
            env.update(
                {
                    "INDEX_VALUATION_RUNTIME_DIR": str(runtime),
                    "INDEX_VALUATION_PYTHON_BIN": str(fake_python),
                    "INDEX_VALUATION_TEST_CALLS": str(calls),
                    "INDEX_VALUATION_DELIVERY_SLOT": "morning",
                }
            )
            result = subprocess.run(
                ["/bin/zsh", str(update)], env=env, capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            recorded = calls.read_text(encoding="utf-8")
            self.assertIn("update_index_valuation_daily.py", recorded)
            self.assertIn("--slot morning", recorded)
            self.assertIn("--runtime", recorded)

    def test_morning_updater_retries_us_three_times_then_builds_cross_market_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report_dir = root / "reports" / "index_valuation"
            report_dir.mkdir(parents=True)
            for suffix, market in (("cn", "CN"), ("cn_broad", "CN_BROAD"), ("us", "US")):
                (report_dir / ("2026-08-17_%s.json" % suffix)).write_text(
                    json.dumps({"metadata": {"market": market, "report_date": "2026-08-17"}}),
                    encoding="utf-8",
                )
            calls = []

            def run(command, **kwargs):
                calls.append(command)
                if "collect" in command and len([x for x in calls if "collect" in x]) < 3:
                    return subprocess.CompletedProcess(command, 1, "", "temporary connection failure")
                if "collect" in command:
                    publish_shards(command, kwargs)
                if "update" in command:
                    publish_report(command, root)
                return subprocess.CompletedProcess(command, 0, "{}", "")

            env = {
                "INDEX_VALUATION_COLLECT_ATTEMPTS": "3",
                "INDEX_VALUATION_RETRY_DELAYS": "0,0",
            }
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                update_index_valuation_daily, '_expected_us_close_date', return_value='2026-08-17'
            ), mock.patch.object(update_index_valuation_daily, '_expected_cn_close_date', return_value='2026-08-17'), mock.patch.object(
                update_index_valuation_daily.subprocess, "run", side_effect=run
            ):
                code = update_index_valuation_daily.main(
                    ["--slot", "morning", "--runtime", str(root), "--python-bin", "python"]
                )
            self.assertEqual(code, 0)
            collect_calls = [call for call in calls if "collect" in call]
            self.assertEqual(len(collect_calls), 3)
            self.assertTrue(all("US" in call for call in collect_calls))
            self.assertIn("--scope", calls[-1])
            self.assertEqual(calls[-1][calls[-1].index("--scope") + 1], "MORNING")
            manifest = json.loads((report_dir / "latest_collection_status.json").read_text())
            self.assertEqual(manifest["markets"]["US"]["status"], "updated")
            self.assertEqual(manifest["markets"]["US"]["attempts"], 3)
            self.assertEqual(
                manifest["markets"]["CN"]["status"], "previous_close_market_not_open"
            )

    def test_morning_successful_command_with_old_us_trade_date_cannot_send(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reports = root / 'reports/index_valuation'
            reports.mkdir(parents=True)
            (reports/'2026-10-06_us.json').write_text(json.dumps({'metadata': {'market': 'US', 'report_date': '2026-10-06'}}))
            calls = []
            def run(command, **kwargs):
                calls.append(command)
                return subprocess.CompletedProcess(command, 0, '{}', '')
            with mock.patch.dict(os.environ, {'INDEX_VALUATION_RETRY_DELAYS': '0,0', 'INDEX_VALUATION_PUBLICATION_RETRY_DELAYS': '0,0'}, clear=False), \
                 mock.patch.object(update_index_valuation_daily, '_expected_us_close_date', return_value='2026-10-07'), \
                 mock.patch.object(update_index_valuation_daily.subprocess, 'run', side_effect=run):
                code = update_index_valuation_daily.main(['--slot', 'morning', '--runtime', str(root), '--python-bin', 'python'])
            self.assertEqual(code, 1)
            self.assertEqual(len(calls), 3)
            manifest = json.loads((reports/'latest_collection_status.json').read_text())
            self.assertEqual(manifest['markets']['US']['status'], 'stale_previous_data')
            self.assertEqual(manifest['markets']['US']['trade_date'], '2026-10-06')
            self.assertEqual(manifest['required_us_trade_date'], '2026-10-07')
            self.assertEqual(manifest['us_freshness_gate_version'], 'nyse-completed-session-v2')
            self.assertNotIn('signals', [part for call in calls for part in call])

    def test_morning_delivery_rechecks_us_trade_date(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            digest = root/'digest.json'
            digest.write_text(json.dumps({'delivery_scope': 'MORNING', 'included_markets': ['US'],
                'market_collection_status': {'US': {'status': 'updated', 'trade_date': '2026-10-06'}},
                'market_trade_dates': {'US': '2026-10-06'}}))
            args = type('Args', (), dict(digest=str(digest), feishu_config=str(root/'config.json'),
                state=str(root/'state.json'), calendar_date='2026-10-08', delivery_slot='morning'))()
            with self.assertRaisesRegex(SystemExit, '不是预期的2026-10-07'):
                send_index_valuation_digest._run(args)
            self.assertFalse((root/'state.json').exists())

    def test_morning_network_failure_is_distinct_from_stale_success(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);reports=root/'reports/index_valuation';reports.mkdir(parents=True)
            (reports/'2026-10-06_us.json').write_text(json.dumps({'metadata': {'report_date': '2026-10-06'}}))
            failed=subprocess.CompletedProcess(['collect'],1,'','network error')
            with mock.patch.dict(os.environ, {'INDEX_VALUATION_RETRY_DELAYS': '0,0'}, clear=False), \
                 mock.patch.object(update_index_valuation_daily, '_expected_us_close_date', return_value='2026-10-07'), \
                 mock.patch.object(update_index_valuation_daily.subprocess, 'run', return_value=failed):
                self.assertEqual(update_index_valuation_daily.main(['--slot','morning','--runtime',str(root),'--python-bin','python']),1)
            manifest=json.loads((reports/'latest_collection_status.json').read_text())
            self.assertEqual(manifest['markets']['US']['status'],'failed_previous_data')

    def test_us_morning_expected_date_skips_weekend(self):
        import datetime as dt
        self.assertEqual(update_index_valuation_daily._expected_us_close_date(dt.date(2026,10,8)), '2026-10-07')
        self.assertEqual(update_index_valuation_daily._expected_us_close_date(dt.date(2026,10,12)), '2026-10-09')

    def test_evening_market_failure_does_not_block_other_markets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report_dir = root / "reports" / "index_valuation"
            report_dir.mkdir(parents=True)
            (report_dir / "2026-08-16_cn.json").write_text(
                json.dumps({"metadata": {"market": "CN", "report_date": "2026-08-16"}}),
                encoding="utf-8",
            )
            calls = []

            def run(command, **kwargs):
                calls.append(command)
                if "collect" in command and command[command.index("--market") + 1] == "CN":
                    return subprocess.CompletedProcess(command, 1, "", "CN connection unavailable")
                if "collect" in command:
                    publish_shards(command, kwargs)
                if "update" in command:
                    publish_report(command, root)
                return subprocess.CompletedProcess(command, 0, "{}", "")

            with mock.patch.dict(
                os.environ,
                {"INDEX_VALUATION_COLLECT_ATTEMPTS": "3", "INDEX_VALUATION_RETRY_DELAYS": "0,0"},
                clear=False,
            ), mock.patch.object(update_index_valuation_daily.subprocess, "run", side_effect=run), \
                 mock.patch.object(update_index_valuation_daily, "_expected_us_close_date", return_value="2026-08-17"), \
                 mock.patch.object(update_index_valuation_daily, "_expected_cn_close_date", return_value="2026-08-17"):
                code = update_index_valuation_daily.main(
                    ["--slot", "evening", "--runtime", str(root), "--python-bin", "python"]
                )
            self.assertEqual(code, 0)
            manifest = json.loads((report_dir / "latest_collection_status.json").read_text())
            self.assertEqual(manifest["markets"]["CN"]["status"], "failed_previous_data")
            self.assertEqual(manifest["markets"]["CN"]["attempts"], 3)
            self.assertEqual(manifest["markets"]["CN_BROAD"]["status"], "updated")
            self.assertEqual(manifest["markets"]["US"]["status"], "updated")
            self.assertEqual(calls[-1][calls[-1].index("--scope") + 1], "ALL")

    def test_morning_runner_sends_morning_digest_by_email_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = root / "service"
            runtime = service / "index_valuation_runtime"
            scripts = runtime / "scripts"
            reports = runtime / "reports" / "index_valuation"
            scripts.mkdir(parents=True)
            reports.mkdir(parents=True)
            runner = service / "run_index_valuation_digest.sh"
            runner.write_bytes(
                (PROJECT_ROOT / "scripts/run_index_valuation_digest.sh").read_bytes()
            )
            runner.chmod(0o755)
            update = scripts / "update_index_valuation_daily.sh"
            update.write_text("#!/bin/zsh\nexit 0\n", encoding="utf-8")
            update.chmod(0o755)
            marker = root / "send-args"
            sender = scripts / "send_index_valuation_email.py"
            sender.write_text(
                "import os,sys\nopen(os.environ['INDEX_VALUATION_TEST_MARKER'],'w').write(' '.join(sys.argv))\n",
                encoding="utf-8",
            )
            (scripts / "apple_mail_index_delivery.applescript").write_text("", encoding="utf-8")
            (service / "index_valuation_email_config.json").write_text("{}", encoding="utf-8")
            env = os.environ.copy()
            env.update(
                {
                    "WEIBO_ARCHIVE_SERVICE_DIR": str(service),
                    "INDEX_VALUATION_RUNTIME_DIR": str(runtime),
                    "INDEX_VALUATION_DELIVERY_SLOT_OVERRIDE": "morning",
                    "INDEX_VALUATION_TEST_MARKER": str(marker),
                    "INDEX_VALUATION_SKIP_FAILURE_NOTIFY": "1",
                }
            )
            result = subprocess.run(
                ["/bin/zsh", str(runner)], env=env, capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            args = marker.read_text(encoding="utf-8")
            self.assertIn("latest_signals_morning.json", args)
            self.assertIn("--action send", args)
            self.assertIn("--slot morning", args)
            self.assertIn("index_valuation_email_config.json", args)
            self.assertNotIn("feishu", args.lower())

    def test_manual_update_does_not_deliver(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = root / "service"
            scripts = service / "index_valuation_runtime" / "scripts"
            scripts.mkdir(parents=True)
            runner = service / "run_index_valuation_digest.sh"
            runner.write_bytes((PROJECT_ROOT / "scripts/run_index_valuation_digest.sh").read_bytes())
            update = scripts / "update_index_valuation_daily.sh"
            update.write_text("#!/bin/zsh\nexit 0\n", encoding="utf-8")
            update.chmod(0o755)
            (scripts / "send_index_valuation_email.py").write_text("raise RuntimeError('sent')")
            (scripts / "apple_mail_index_delivery.applescript").write_text("")
            env = os.environ.copy()
            env.update({"WEIBO_ARCHIVE_SERVICE_DIR": str(service),
                        "INDEX_VALUATION_SKIP_SEND": "1",
                        "INDEX_VALUATION_DELIVERY_SLOT_OVERRIDE": "evening"})
            result = subprocess.run(["/bin/zsh", str(runner)], env=env,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("delivery skipped", result.stdout)

    def test_exit_trap_preserves_failure_and_invokes_alert(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = root / "service"
            runtime = service / "index_valuation_runtime"
            scripts = runtime / "scripts"
            scripts.mkdir(parents=True)
            runner = service / "run_index_valuation_digest.sh"
            runner.write_bytes(
                (PROJECT_ROOT / "scripts/run_index_valuation_digest.sh").read_bytes()
            )
            runner.chmod(0o755)
            update = scripts / "update_index_valuation_daily.sh"
            update.write_text("#!/bin/zsh\nexit 42\n", encoding="utf-8")
            update.chmod(0o755)
            marker = root / "alert-args"
            alert = scripts / "send_index_valuation_email.py"
            alert.write_text(
                "import os,sys\nopen(os.environ['INDEX_VALUATION_TEST_MARKER'],'w').write(' '.join(sys.argv))\n",
                encoding="utf-8",
            )
            (scripts / "apple_mail_index_delivery.applescript").write_text("", encoding="utf-8")
            (service / "index_valuation_email_config.json").write_text("{}", encoding="utf-8")
            env = os.environ.copy()
            env.update(
                {
                    "WEIBO_ARCHIVE_SERVICE_DIR": str(service),
                    "INDEX_VALUATION_RUNTIME_DIR": str(runtime),
                    "INDEX_VALUATION_TEST_MARKER": str(marker),
                }
            )
            result = subprocess.run(
                ["/bin/zsh", str(runner)], env=env, capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 42, result.stderr)
            args = marker.read_text(encoding="utf-8")
            self.assertIn("--action failure", args)
            self.assertIn("--exit-code 42", args)
            self.assertNotIn("read-only variable", result.stderr)


if __name__ == "__main__":
    unittest.main()
