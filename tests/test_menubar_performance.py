import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "WeiboArchiveMenuBar.swift").read_text(
    encoding="utf-8"
)


class MenuBarPerformanceGuards(unittest.TestCase):
    def test_running_service_is_not_reported_as_unknown_exit(self):
        start = SOURCE.index("func serviceStatus()")
        end = SOURCE.index("final class AppDelegate", start)
        body = SOURCE[start:end]
        self.assertIn('state = running', body)
        self.assertIn('后台服务：运行中', body)
        self.assertIn('后台服务：已注册，等待下次启动', body)

    def test_process_pipe_is_drained_before_wait(self):
        drain = SOURCE.index("readDataToEndOfFile()")
        wait = SOURCE.index("process.waitUntilExit()")
        self.assertLess(drain, wait)

    def test_log_tail_is_bounded_instead_of_reading_entire_file(self):
        start = SOURCE.index("func readTail")
        end = SOURCE.index("func monitorSummary", start)
        body = SOURCE[start:end]
        self.assertIn("64 * 1024", body)
        self.assertNotIn("String(contentsOfFile", body)

    def test_periodic_rebuild_does_not_run_launchctl_on_main_thread(self):
        start = SOURCE.index("private func rebuildMenu")
        end = SOURCE.index("private func buildWindow", start)
        body = SOURCE[start:end]
        self.assertNotIn("serviceStatus()", body)
        self.assertNotIn("monitorSummary()", body)
        self.assertNotIn("scheduleInfo()", body)
        self.assertNotIn("loadFeishuConfig()", body)
        self.assertNotIn("loadDeepSeekConfig()", body)
        self.assertNotIn("readTail(", body)
        self.assertIn("refreshServiceStatusInBackground()", body)
        self.assertIn("Timer(timeInterval: 300", SOURCE)

    def test_html_escape_csp_and_subprocess_timeouts_present(self):
        esc_start = SOURCE.index("func htmlEscape")
        esc_end = SOURCE.index("func inlineMarkdown", esc_start)
        esc_body = SOURCE[esc_start:esc_end]
        self.assertIn("&quot;", esc_body)
        self.assertIn("&#39;", esc_body)
        self.assertIn("Content-Security-Policy", SOURCE)
        self.assertIn("allowsContentJavaScript = false", SOURCE)
        self.assertIn("timeout: TimeInterval =", SOURCE)
        self.assertIn("func runSeparatingStderr", SOURCE)
        self.assertIn("isManualFeishuSending", SOURCE)

    def test_valuation_report_render_is_off_main_thread(self):
        start = SOURCE.index("@objc private func refreshValuationDashboard")
        end = SOURCE.index("@objc private func updateValuationData", start)
        body = SOURCE[start:end]
        self.assertIn("DispatchQueue.global", body)
        self.assertIn("DispatchQueue.main.async", body)

    def test_horizontal_table_header_does_not_cover_first_row(self):
        self.assertIn("th { position:sticky; top:0;", SOURCE)
        self.assertNotIn("th { position:sticky; top:54px;", SOURCE)
        self.assertNotIn("th { top:90px; }", SOURCE)

    def test_account_markdown_read_and_render_are_off_main_thread(self):
        start = SOURCE.index("private func loadSelectedMarkdownIfNeeded")
        end = SOURCE.index("@objc private func showWindow", start)
        body = SOURCE[start:end]
        background = body.index("DispatchQueue.global")
        full_read = body.index("String(contentsOfFile")
        main_update = body.index("DispatchQueue.main.async", full_read)
        self.assertLess(background, full_read)
        self.assertLess(full_read, main_update)
        self.assertIn("markdownLoadGeneration", body)

    def test_manual_feishu_send_uses_structured_json_and_timeouts(self):
        start = SOURCE.index("private func postToOfficialFeishu")
        end = SOURCE.index("private func selectInterval", start)
        body = SOURCE[start:end]
        self.assertIn("JSONSerialization.data", body)
        self.assertIn("URLComponents", body)
        self.assertGreaterEqual(body.count("timeoutInterval = 12"), 2)
        self.assertIn("发送结果未知", body)

    def test_valuation_update_has_duplicate_run_guard(self):
        start = SOURCE.index("@objc private func updateValuationData")
        end = SOURCE.index("@objc private func openValuationReportFolder", start)
        body = SOURCE[start:end]
        self.assertIn("isValuationUpdateRunning", body)
        self.assertIn("guard !isValuationUpdateRunning", body)

    def test_email_preview_scrolls_and_keeps_buttons_in_footer(self):
        start = SOURCE.index("private func showEmailPreview")
        end = SOURCE.index("@objc private func openLogs", start)
        body = SOURCE[start:end]
        self.assertIn("web.autoresizingMask = [.width, .height]", body)
        self.assertIn("window.minSize = NSSize(width: 560, height: 440)", body)
        self.assertIn("web.loadFileURL", body)
        self.assertNotIn("String(contentsOfFile", body)
        self.assertIn("guard let request = emailPreviewRequest, !request.path.isEmpty", body)
        self.assertIn("DispatchQueue.global", body)


if __name__ == "__main__":
    unittest.main()
