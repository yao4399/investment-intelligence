import datetime as dt
from email import policy
from email.parser import BytesParser
import json
import io
from contextlib import redirect_stdout
import smtplib
import tempfile
from pathlib import Path
import unittest
from unittest import mock

from index_valuation.email_delivery import _target, deliver
from index_valuation.smtp_delivery import SMTPTransport, SMTPDeliveryError, message_id
from scripts import send_index_valuation_email as cli
from tests.test_index_email import fixture


class SMTPTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        secret = self.root / "credential.json"
        secret.write_text(json.dumps({"sender": "sample@example.org", "password": "private-test-code"}))
        secret.chmod(0o600)
        self.config = {"enabled": True, "transport": "smtp", "sender": "sample@example.org",
                       "recipient": "recipient@example.com", "smtp_host": "smtp.gmail.com",
                       "smtp_port": 465, "smtp_security": "ssl", "credential_file": str(secret)}
        self.client = mock.Mock()
        self.client.mail.return_value = (250, b"ok")
        self.client.rcpt.return_value = (250, b"ok")
        self.client.data.return_value = (250, b"accepted")
        self.client.noop.return_value = (250, b"ok")

    def send(self):
        return deliver(self.root / "state.json", self.config, "2026-10-09", "morning",
                       "中文指数研究报告", "正文\n费率与额度\n", None, SMTPTransport(self.config))

    def item(self):
        return json.loads((self.root / "state.json").read_text())["outbox"]["2026-10-09:morning"]

    def test_tls_headers_unicode_and_server_acceptance_receipt(self):
        with mock.patch("index_valuation.smtp_delivery.smtplib.SMTP_SSL", return_value=self.client) as constructor:
            self.assertEqual(self.send(), 0)
            self.assertEqual(self.send(), 0)
        constructor.assert_called_once()
        self.assertTrue(constructor.call_args.kwargs["context"].check_hostname)
        wire = self.client.data.call_args.args[0]
        self.assertIn(b"\r\n", wire)
        message = BytesParser(policy=policy.default).parsebytes(wire)
        self.assertEqual(str(message["Subject"]), "中文指数研究报告")
        self.assertIn("费率与额度", message.get_content())
        self.assertEqual(message["Message-ID"], self.item()["message_id"])
        self.assertEqual(self.item()["receipt"], "accepted_by_smtp_server")
        self.assertNotIn("private-test-code", (self.root / "state.json").read_text())
        self.assertEqual(self.client.data.call_count, 1)

    def test_starttls_precedes_authentication(self):
        self.config.update(smtp_security="starttls", smtp_port=587)
        with mock.patch("index_valuation.smtp_delivery.smtplib.SMTP", return_value=self.client):
            SMTPTransport(self.config).check_connection()
        calls = [c[0] for c in self.client.method_calls]
        self.assertEqual(calls[:5], ["ehlo", "starttls", "ehlo", "login", "noop"])
        self.client.mail.assert_not_called()
        self.client.data.assert_not_called()

    def test_plaintext_transport_is_refused(self):
        self.config["smtp_security"] = "none"
        with self.assertRaisesRegex(ValueError, "SSL"):
            SMTPTransport(self.config)

    def test_world_readable_and_symlink_credentials_are_refused(self):
        secret = Path(self.config["credential_file"])
        secret.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "当前用户"):
            SMTPTransport(self.config)
        secret.chmod(0o600)
        link = self.root / "link.json"
        link.symlink_to(secret)
        self.config["credential_file"] = str(link)
        with self.assertRaises(ValueError):
            SMTPTransport(self.config)

    def test_credentials_cannot_be_reused_after_sender_change(self):
        self.config["sender"] = "other@example.org"
        with self.assertRaisesRegex(ValueError, "当前发件账号"):
            SMTPTransport(self.config)

    def test_authentication_failure_is_retryable_and_reply_is_redacted(self):
        self.client.login.side_effect = smtplib.SMTPAuthenticationError(535, b"private-test-code")
        with mock.patch("index_valuation.smtp_delivery.smtplib.SMTP_SSL", return_value=self.client):
            self.assertEqual(self.send(), 1)
            self.assertEqual(self.item()["state"], "retryable_failed")
            self.client.login.side_effect = None
            self.assertEqual(self.send(), 0)
        self.assertEqual(self.client.data.call_count, 1)
        self.assertNotIn("private-test-code", (self.root / "state.json").read_text())

    def test_timeout_in_data_is_unknown_and_survives_restart_without_resend(self):
        self.client.data.side_effect = TimeoutError("uncertain")
        with mock.patch("index_valuation.smtp_delivery.smtplib.SMTP_SSL", return_value=self.client):
            self.assertEqual(self.send(), 1)
            self.client.data.side_effect = None
            self.assertEqual(self.send(), 1)
        self.assertEqual(self.item()["state"], "delivery_unknown")
        self.assertTrue(self.item()["requires_review"])
        self.assertEqual(self.client.data.call_count, 1)

    def test_explicit_data_rejection_is_safe_to_retry(self):
        self.client.data.side_effect = smtplib.SMTPDataError(451, b"private-test-code")
        with mock.patch("index_valuation.smtp_delivery.smtplib.SMTP_SSL", return_value=self.client):
            self.assertEqual(self.send(), 1)
        self.assertEqual(self.item()["state"], "retryable_failed")
        self.assertNotIn("private-test-code", self.item()["last_error"])

    def test_recipient_rejected_before_data_does_not_submit_body(self):
        self.client.rcpt.return_value = (550, b"rejected")
        with mock.patch("index_valuation.smtp_delivery.smtplib.SMTP_SSL", return_value=self.client):
            self.assertEqual(self.send(), 1)
        self.client.data.assert_not_called()
        self.assertEqual(self.item()["state"], "retryable_failed")

    def test_connection_close_error_does_not_undo_server_acceptance(self):
        self.client.close.side_effect = OSError("closed")
        with mock.patch("index_valuation.smtp_delivery.smtplib.SMTP_SSL", return_value=self.client):
            self.assertEqual(self.send(), 0)
        self.assertEqual(self.item()["state"], "sent")

    def test_crash_after_sending_state_is_not_retried(self):
        item = {"state": "sending", "subject": "subject", "body": "body", "attempts": 1,
                "created_at": dt.datetime.now(dt.timezone.utc).isoformat(), "target": _target(self.config)}
        (self.root / "state.json").write_text(json.dumps({"schema_version": "index-email-delivery-v1", "outbox": {"2026-10-09:morning": item}}))
        with mock.patch("index_valuation.smtp_delivery.smtplib.SMTP_SSL") as constructor:
            self.assertEqual(self.send(), 1)
        constructor.assert_not_called()
        self.assertEqual(self.item()["state"], "delivery_unknown")

    def test_confirmed_apple_mail_slot_is_not_resent_after_switch(self):
        item = {"state": "sent", "target": "old-apple-target", "created_at": "2026-10-09T00:00:00+00:00", "sent_at": "2026-10-09T00:01:00+00:00"}
        (self.root / "state.json").write_text(json.dumps({"schema_version": "index-email-delivery-v1", "outbox": {"2026-10-09:morning": item}}))
        with mock.patch("index_valuation.smtp_delivery.smtplib.SMTP_SSL") as constructor:
            self.assertEqual(self.send(), 0)
        constructor.assert_not_called()

    def test_pending_old_transport_requires_review(self):
        item = {"state": "pending", "target": "old-apple-target", "created_at": "2026-10-09T00:00:00+00:00"}
        (self.root / "state.json").write_text(json.dumps({"schema_version": "index-email-delivery-v1", "outbox": {"2026-10-09:morning": item}}))
        with mock.patch("index_valuation.smtp_delivery.smtplib.SMTP_SSL") as constructor:
            self.assertEqual(self.send(), 1)
        constructor.assert_not_called()
        self.assertTrue(self.item()["requires_review"])

    def test_manual_preview_is_bound_to_sender_and_server(self):
        draft = {"recipient": self.config["recipient"], "target": "old-target"}
        with self.assertRaisesRegex(ValueError, "重新预览"):
            cli._deliver(draft, self.config, self.root / "state.json")

    def test_cli_check_is_read_only_and_does_not_open_mail(self):
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config))
        with mock.patch("index_valuation.smtp_delivery.smtplib.SMTP_SSL", return_value=self.client), mock.patch("subprocess.run") as subprocess_run:
            self.assertEqual(cli.main(["--action", "check", "--config", str(path)]), 0)
        subprocess_run.assert_not_called()
        self.client.mail.assert_not_called()
        self.assertFalse((self.root / "state.json").exists())

    def test_disabling_automatic_email_preserves_manual_transport(self):
        self.config["auto_send_enabled"] = False
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config))
        with mock.patch.object(cli, "_deliver") as delivery:
            self.assertEqual(cli.main(["--action", "send", "--config", str(path), "--state", str(self.root / "state.json"), "--calendar-date", "2026-10-09", "--slot", "morning"]), 0)
        delivery.assert_not_called()
        with mock.patch("index_valuation.smtp_delivery.smtplib.SMTP_SSL", return_value=self.client):
            self.assertEqual(self.send(), 0)

    def test_manual_confirmation_has_own_id_and_replay_is_deduplicated(self):
        draft = {"recipient": self.config["recipient"], "target": _target(self.config),
                 "calendar_date": "2026-10-09", "slot": "manual", "request_id": "a" * 32,
                 "subject": "subject", "body": "body"}
        with mock.patch("index_valuation.smtp_delivery.smtplib.SMTP_SSL", return_value=self.client):
            self.assertEqual(cli._deliver(draft, self.config, self.root / "state.json"), 0)
            self.assertEqual(cli._deliver(draft, self.config, self.root / "state.json"), 0)
            draft["request_id"] = "b" * 32
            self.assertEqual(cli._deliver(draft, self.config, self.root / "state.json"), 0)
        self.assertEqual(self.client.data.call_count, 2)
        self.assertEqual(len(json.loads((self.root / "state.json").read_text())["outbox"]), 2)

    def test_preview_warns_about_existing_uncertainty_without_changing_old_outbox(self):
        day, digest = fixture(self.root)
        (self.root / "digest.json").write_text(json.dumps(digest))
        (self.root / "config.json").write_text(json.dumps(self.config))
        old = {"outbox": {"old": {"state": "delivery_unknown"}}}
        (self.root / "state.json").write_text(json.dumps(old))
        output = io.StringIO()
        with redirect_stdout(output), mock.patch.object(cli, '_expected_us_close_date', return_value='2026-10-07'):
            self.assertEqual(cli.main(["--action", "prepare", "--config", str(self.root / "config.json"),
                "--state", str(self.root / "state.json"), "--calendar-date", day, "--slot", "manual",
                "--digest", str(self.root / "digest.json"), "--reports", str(self.root),
                "--draft-directory", str(self.root / "drafts")]), 0)
        preview = json.loads(output.getvalue())
        self.assertIn("内容可能与旧邮件重复", preview["preview"])
        draft = json.loads(Path(preview["draft_path"]).read_text())
        self.assertEqual(draft["target"], _target(self.config))
        self.assertEqual(len(draft["request_id"]), 32)
        self.assertNotIn("内容可能与旧邮件重复", draft["body"])
        self.assertEqual(json.loads((self.root / "state.json").read_text()), old)


if __name__ == "__main__":
    unittest.main()
