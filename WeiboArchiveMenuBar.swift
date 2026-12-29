import AppKit
import Foundation
import WebKit

let serviceLabel = "org.investmentintelligence.weibo.archive"
let home = FileManager.default.homeDirectoryForCurrentUser.path
let serviceDir = "\(home)/.investment_intelligence"
let serviceTool = "\(serviceDir)/weibo_archive_service.sh"
let accountsDir = "\(serviceDir)/accounts"
let statusFilePath = "\(serviceDir)/monitor_status.json"
let accountsConfigPath = "\(serviceDir)/weibo_accounts.json"
let xueqiuAccountsConfigPath = "\(serviceDir)/xueqiu_accounts.json"
let scheduleConfigPath = "\(serviceDir)/schedule_config.json"
let feishuConfigPath = "\(serviceDir)/feishu_config.json"
let deepseekConfigPath = "\(serviceDir)/deepseek_config.json"
let envPath = "\(serviceDir)/.env"
let stdoutLogPath = "\(serviceDir)/logs/launchd.out.log"
let stderrLogPath = "\(serviceDir)/logs/launchd.err.log"
let menuLogPath = "\(serviceDir)/logs/menubar.debug.log"
let valuationRuntimeDir = "\(serviceDir)/index_valuation_runtime"
let valuationReportDir = "\(valuationRuntimeDir)/reports/index_valuation"
let valuationUpdateTool = "\(valuationRuntimeDir)/scripts/update_index_valuation_daily.sh"
let valuationSignalsPath = "\(valuationReportDir)/latest_signals.json"
let discoveryRuntimeDir = "\(serviceDir)/author_discovery_runtime"
let discoveryDataDir = "\(discoveryRuntimeDir)/data"
let indexEmailConfigPath = "\(serviceDir)/index_valuation_email_config.json"

func protectPrivateFile(_ path: String) {
    try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: path)
}

func writePrivateData(_ data: Data, to path: String) {
    let targetURL = URL(fileURLWithPath: path)
    let dirURL = targetURL.deletingLastPathComponent()
    try? FileManager.default.createDirectory(at: dirURL, withIntermediateDirectories: true)
    let tempPath = dirURL.appendingPathComponent(".\(targetURL.lastPathComponent).\(ProcessInfo.processInfo.processIdentifier).\(UUID().uuidString).tmp").path
    if FileManager.default.createFile(atPath: tempPath, contents: data, attributes: [.posixPermissions: 0o600]) {
        if rename(tempPath, path) != 0 {
            try? FileManager.default.removeItem(atPath: tempPath)
            try? data.write(to: targetURL, options: .atomic)
            protectPrivateFile(path)
        }
    } else {
        try? data.write(to: targetURL, options: .atomic)
        protectPrivateFile(path)
    }
}

func writePrivateText(_ text: String, to path: String) {
    writePrivateData(Data(text.utf8), to: path)
}

private let debugLogQueue = DispatchQueue(label: "org.investmentintelligence.weibo.menubar.debuglog", qos: .utility)

func debugLog(_ message: String) {
    let stamp = ISO8601DateFormatter().string(from: Date())
    let line = "[\(stamp)] \(message)\n"
    debugLogQueue.async {
        let url = URL(fileURLWithPath: menuLogPath)
        if let data = line.data(using: .utf8) {
            let maximumBytes: UInt64 = 512 * 1024
            let backupPath = menuLogPath + ".1"
            if let attributes = try? FileManager.default.attributesOfItem(atPath: menuLogPath),
               let size = attributes[.size] as? NSNumber,
               size.uint64Value > maximumBytes {
                try? FileManager.default.removeItem(atPath: backupPath)
                try? FileManager.default.moveItem(atPath: menuLogPath, toPath: backupPath)
            }
            if FileManager.default.fileExists(atPath: menuLogPath),
               let handle = try? FileHandle(forWritingTo: url) {
                handle.seekToEndOfFile()
                handle.write(data)
                try? handle.close()
            } else {
                writePrivateData(data, to: menuLogPath)
            }
        }
    }
}

@discardableResult
func run(_ launchPath: String, _ arguments: [String], timeout: TimeInterval = 300) -> String {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: launchPath)
    process.arguments = arguments

    let pipe = Pipe()
    process.standardOutput = pipe
    process.standardError = pipe

    do {
        try process.run()
    } catch {
        return "Error: \(error.localizedDescription)"
    }

    var timedOut = false
    let timer = DispatchSource.makeTimerSource(queue: DispatchQueue.global(qos: .utility))
    timer.schedule(deadline: .now() + timeout)
    timer.setEventHandler {
        if process.isRunning {
            timedOut = true
            process.terminate()
            DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + 3) {
                if process.isRunning {
                    kill(process.processIdentifier, SIGKILL)
                }
            }
        }
    }
    timer.resume()

    // Drain while the child is alive. Waiting first can deadlock when output
    // fills the pipe buffer (the old implementation could freeze the UI).
    let data = pipe.fileHandleForReading.readDataToEndOfFile()
    process.waitUntilExit()
    timer.cancel()
    let output = String(data: data, encoding: .utf8) ?? ""
    if timedOut {
        return output + "\nError: command timed out after \(Int(timeout))s"
    }
    if process.terminationStatus != 0 {
        return output + "\nError: command exited with status \(process.terminationStatus)"
    }
    return output
}

func runSeparatingStderr(_ launchPath: String, _ arguments: [String], timeout: TimeInterval = 120) -> (stdout: String, stderr: String, status: Int32, timedOut: Bool) {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: launchPath)
    process.arguments = arguments
    let outPipe = Pipe()
    let errPipe = Pipe()
    process.standardOutput = outPipe
    process.standardError = errPipe

    do {
        try process.run()
    } catch {
        return ("", error.localizedDescription, -1, false)
    }

    var timedOut = false
    let timer = DispatchSource.makeTimerSource(queue: DispatchQueue.global(qos: .utility))
    timer.schedule(deadline: .now() + timeout)
    timer.setEventHandler {
        if process.isRunning {
            timedOut = true
            process.terminate()
            DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + 3) {
                if process.isRunning {
                    kill(process.processIdentifier, SIGKILL)
                }
            }
        }
    }
    timer.resume()

    var outData = Data()
    var errData = Data()
    let group = DispatchGroup()
    group.enter()
    DispatchQueue.global(qos: .utility).async {
        outData = outPipe.fileHandleForReading.readDataToEndOfFile()
        group.leave()
    }
    group.enter()
    DispatchQueue.global(qos: .utility).async {
        errData = errPipe.fileHandleForReading.readDataToEndOfFile()
        group.leave()
    }
    group.wait()
    process.waitUntilExit()
    timer.cancel()
    return (
        String(data: outData, encoding: .utf8) ?? "",
        String(data: errData, encoding: .utf8) ?? "",
        process.terminationStatus,
        timedOut
    )
}

func readTail(_ path: String, lines: Int = 8) -> String {
    let url = URL(fileURLWithPath: path)
    guard let handle = try? FileHandle(forReadingFrom: url) else {
        return "暂无日志"
    }
    defer { try? handle.close() }
    let size = ((try? FileManager.default.attributesOfItem(atPath: path)[.size]) as? NSNumber)?.uint64Value ?? 0
    let maximumTailBytes: UInt64 = 64 * 1024
    handle.seek(toFileOffset: size > maximumTailBytes ? size - maximumTailBytes : 0)
    let data = handle.readDataToEndOfFile()
    guard let text = String(data: data, encoding: .utf8) else { return "暂无日志" }
    let rows = text.split(separator: "\n", omittingEmptySubsequences: false)
    return rows.suffix(lines).joined(separator: "\n")
}

func emailReviewText(details: Bool) -> String {
    let files = [("指数", "index_valuation_email_state.health.json"),
                 ("博主晚报", "author_discovery_runtime/data/evening_email_state.health.json")]
    var lines: [String] = []
    for (channel, file) in files {
        guard let data = try? Data(contentsOf: URL(fileURLWithPath: "\(serviceDir)/\(file)")),
              let health = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let pending = health["pending_count"] as? Int,
              let unknown = health["delivery_unknown_count"] as? Int else {
            lines.append(channel + "暂无交付状态")
            continue
        }
        lines.append("\(channel)待处理 \(pending) 封，待核实 \(unknown) 封")
        if !details { continue }
        for row in health["reviews"] as? [[String: Any]] ?? [] {
            let batch = row["batch"] as? String ?? "未知批次"
            let review = row["review"] as? [String: Any] ?? [:]
            let state = row["state"] as? String ?? ""
            let labels = ["sent": "已确认提交", "expired": "已过期", "retryable_failed": "发送失败",
                          "delivery_unknown": "证据不足，保留待核实", "pending": "待发送", "sending": "发送中"]
            let action = review["action"] as? String ?? labels[state] ?? state
            let time = review["at"] as? String ?? row["expired_at"] as? String ?? row["failed_at"] as? String ?? ""
            lines.append("\(channel) · \(batch) · 尝试 \(row["attempts"] as? Int ?? 0) 次\n最近错误 \(row["last_error"] as? String ?? "无")\n\(time) \(action)\n")
        }
    }
    return lines.joined(separator: details ? "\n" : " · ")
}

func monitorSummary() -> (title: String, detail: String) {
    guard let data = try? Data(contentsOf: URL(fileURLWithPath: statusFilePath)),
          let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
          let accounts = object["accounts"] as? [[String: Any]] else {
        return ("账号监控：暂无多账号状态", "状态文件：\(statusFilePath)")
    }

    func integer(_ row: [String: Any], _ key: String) -> Int {
        if let value = row[key] as? Int { return value }
        if let value = row[key] as? NSNumber { return value.intValue }
        return 0
    }
    let fetchOKCount = accounts.filter {
        ($0["fetch_ok"] as? Bool) ?? (($0["ok"] as? Bool) == true)
    }.count
    let deliveryFailures = accounts.reduce(0) {
        $0 + integer($1, "failed_count") + integer($1, "delivery_unknown_count")
    }
    let pendingCount = accounts.reduce(0) { $0 + integer($1, "pending_count") }
    let finishedAt = object["finished_at"] as? String ?? ""
    let finishedDate = ISO8601DateFormatter().date(from: finishedAt)
    let schedule = scheduleInfo()
    let maximumAge = TimeInterval(schedule.interval * 60 + schedule.jitter + 600)
    let statusIsStale = finishedDate.map { Date().timeIntervalSince($0) > maximumAge } ?? true
    let formatter = DateFormatter()
    formatter.dateFormat = "MM-dd HH:mm"
    let checkedText = finishedDate.map { formatter.string(from: $0) } ?? "未知"
    let needsCookie = accounts.contains { row in
        let error = row["error"] as? String ?? ""
        return error.contains("captcha/show") || error.contains("login.php")
    }
    let title: String
    if needsCookie {
        title = "账号监控：抓取 \(fetchOKCount)/\(accounts.count)，需要更新 Cookie"
    } else if fetchOKCount < accounts.count {
        title = "账号监控：抓取 \(fetchOKCount)/\(accounts.count)，请检查异常或补抓进度，待发送 \(pendingCount)"
    } else if deliveryFailures > 0 {
        title = "账号监控：抓取 \(fetchOKCount)/\(accounts.count)，投递异常 \(deliveryFailures)，待处理 \(pendingCount)"
    } else if pendingCount > 0 {
        title = "账号监控：抓取 \(fetchOKCount)/\(accounts.count)，待发送 \(pendingCount)"
    } else {
        title = "账号监控：抓取 \(fetchOKCount)/\(accounts.count)，投递正常"
    }
    let freshness = statusIsStale ? "状态已过期" : "检查 \(checkedText)"
    let rows = accounts.map { row -> String in
        let name = row["screen_name"] as? String ?? "未知账号"
        let uid = row["uid"] as? String ?? "-"
        let stale = (row["stale"] as? Bool) == true
        let fetchOK = (row["fetch_ok"] as? Bool) ?? ((row["ok"] as? Bool) == true)
        let fetchState = fetchOK ? "抓取成功" : (stale ? "抓取失败，保留旧数据" : "抓取失败")
        let deliveryEnabled = (row["delivery_enabled"] as? Bool) == true
        let deliveryOK = row["delivery_ok"] as? Bool
        let pending = integer(row, "pending_count")
        let failed = integer(row, "failed_count")
        let unknown = integer(row, "delivery_unknown_count")
        let deliveryState = !deliveryEnabled
            ? "投递未启用"
            : (deliveryOK == true ? "投递正常" : "投递异常（待处理 \(pending)，失败 \(failed)，结果未知 \(unknown)）")
        let posts = row["posts"].map { "\($0)" } ?? "-"
        let latest = row["latest_post_at"] as? String ?? "-"
        let markdown = row["markdown"] as? String ?? "-"
        let error = row["error"] as? String
        if let reason = row["gap_reason"] as? String {
            let start = row["gap_start"] as? String ?? "未知"
            let end = row["gap_end"] as? String ?? "未知"
            return "\(name)：\(fetchState)，\(deliveryState)，待核对 \(start) 至 \(end)，已查 \(integer(row, "checked_pages")) 页，停滞 \(integer(row, "stalled_rounds")) 轮，\(reason)"
        }
        if let error {
            return "\(name) (\(uid))：\(fetchState)，\(deliveryState)，错误：\(error)"
        }
        return "\(name) (\(uid))：\(fetchState)，\(deliveryState)，\(posts) 条，最新：\(latest)\n  \(markdown)"
    }
    let platforms = object["platforms"] as? [String: [String: Any]] ?? [:]
    let history = platforms.keys.sorted().map { key in
        "\(key == "weibo" ? "微博" : "雪球")上次完整成功 \(platforms[key]?["last_success_at"] as? String ?? "暂无")"
    }
    return ("\(title) · \(freshness)", (history + rows).joined(separator: "\n"))
}

func scheduleInfo() -> (interval: Int, jitter: Int, line: String) {
    let allowed = [5, 10, 20, 30, 60]
    var interval = 60
    var jitter = 300
    if let data = try? Data(contentsOf: URL(fileURLWithPath: scheduleConfigPath)),
       let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
        if let value = object["interval_minutes"] as? Int, allowed.contains(value) {
            interval = value
        }
        if let value = object["jitter_seconds"] as? Int {
            jitter = max(0, min(300, value))
        }
    }
    let jitterText = jitter >= 60 && jitter % 60 == 0 ? "\(jitter / 60) 分钟" : "\(jitter) 秒"
    return (interval, jitter, "运行间隔：\(interval) 分钟，随机抖动：±\(jitterText)")
}

func writeSchedule(interval: Int, jitter: Int = 300) {
    let payload: [String: Any] = [
        "interval_minutes": interval,
        "jitter_seconds": max(0, min(300, jitter))
    ]
    if let data = try? JSONSerialization.data(withJSONObject: payload, options: [.prettyPrinted, .sortedKeys]) {
        writePrivateData(data, to: scheduleConfigPath)
    }
}

struct WeiboAccount {
    var platform: String
    var uid: String
    var screenName: String
    var enabled: Bool
    var cookieEnv: String
}

struct AccountDocument {
    var platform: String
    var uid: String
    var screenName: String
    var ok: Bool
    var fetchOK: Bool
    var deliveryEnabled: Bool
    var deliveryOK: Bool?
    var pendingCount: Int
    var failedCount: Int
    var deliveryUnknownCount: Int
    var finishedAt: String
    var error: String?
    var posts: String
    var newPosts: String
    var latestPostAt: String
    var markdownPath: String
    var newPostsPath: String
    var latestPostPath: String
}

struct FeishuConfig {
    var appID: String
    var appSecret: String
    var receiverID: String
    var receiverIDType: String
    var autoSendEnabled: Bool
    var autoSendAfter: String
}

func loadFeishuConfig() -> FeishuConfig {
    guard let data = try? Data(contentsOf: URL(fileURLWithPath: feishuConfigPath)),
          let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
        return FeishuConfig(appID: "", appSecret: "", receiverID: "", receiverIDType: "email", autoSendEnabled: false, autoSendAfter: "")
    }
    return FeishuConfig(
        appID: object["app_id"] as? String ?? "",
        appSecret: object["app_secret"] as? String ?? "",
        receiverID: object["receiver_id"] as? String ?? "",
        receiverIDType: object["receiver_id_type"] as? String ?? "email",
        autoSendEnabled: object["auto_send_enabled"] as? Bool ?? false,
        autoSendAfter: object["auto_send_after"] as? String ?? ""
    )
}

func saveFeishuConfig(_ config: FeishuConfig) {
    let payload: [String: Any] = [
        "app_id": config.appID,
        "app_secret": config.appSecret,
        "receiver_id": config.receiverID,
        "receiver_id_type": config.receiverIDType,
        "auto_send_enabled": config.autoSendEnabled,
        "auto_send_after": config.autoSendAfter
    ]
    if let data = try? JSONSerialization.data(withJSONObject: payload, options: [.prettyPrinted, .sortedKeys]) {
        writePrivateData(data, to: feishuConfigPath)
    }
}

struct DeepSeekConfig {
    var enabled: Bool
    var apiKey: String
    var apiKeyEnv: String
    var baseURL: String
    var model: String
    var timeout: Int
}

func loadDeepSeekConfig() -> DeepSeekConfig {
    guard let data = try? Data(contentsOf: URL(fileURLWithPath: deepseekConfigPath)),
          let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
        return DeepSeekConfig(enabled: false, apiKey: "", apiKeyEnv: "DEEPSEEK_API_KEY", baseURL: "https://api.deepseek.com", model: "deepseek-flash", timeout: 120)
    }
    return DeepSeekConfig(
        enabled: object["enabled"] as? Bool ?? false,
        apiKey: object["api_key"] as? String ?? "",
        apiKeyEnv: object["api_key_env"] as? String ?? "DEEPSEEK_API_KEY",
        baseURL: object["base_url"] as? String ?? "https://api.deepseek.com",
        model: object["model"] as? String ?? "deepseek-flash",
        timeout: object["timeout"] as? Int ?? 120
    )
}

func saveDeepSeekConfig(_ config: DeepSeekConfig) {
    let payload: [String: Any] = [
        "enabled": config.enabled,
        "api_key": config.apiKey,
        "api_key_env": config.apiKeyEnv.isEmpty ? "DEEPSEEK_API_KEY" : config.apiKeyEnv,
        "base_url": config.baseURL.isEmpty ? "https://api.deepseek.com" : config.baseURL,
        "model": config.model.isEmpty ? "deepseek-flash" : config.model,
        "thinking": ["type": "enabled"],
        "reasoning_effort": "max",
        "temperature": 0.2,
        "max_tokens": 3000,
        "timeout": max(10, config.timeout)
    ]
    if let data = try? JSONSerialization.data(withJSONObject: payload, options: [.prettyPrinted, .sortedKeys]) {
        writePrivateData(data, to: deepseekConfigPath)
    }
}

func shellUnquote(_ raw: String) -> String {
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    if trimmed.count >= 2 && trimmed.hasPrefix("'") && trimmed.hasSuffix("'") {
        let inner = String(trimmed.dropFirst().dropLast())
        return inner
            .replacingOccurrences(of: "'\"'\"'", with: "'")
            .replacingOccurrences(of: "'\\''", with: "'")
    }
    if trimmed.count >= 2 && trimmed.hasPrefix("\"") && trimmed.hasSuffix("\"") {
        return String(trimmed.dropFirst().dropLast())
            .replacingOccurrences(of: "\\\"", with: "\"")
    }
    return trimmed
}

func loadEnvValue(_ key: String) -> String {
    guard let text = try? String(contentsOfFile: envPath, encoding: .utf8) else {
        return ""
    }
    let plainPrefix = "\(key)="
    let exportPrefix = "export \(key)="
    for rawLine in text.split(separator: "\n") {
        let line = String(rawLine).trimmingCharacters(in: .whitespaces)
        if line.hasPrefix(plainPrefix) {
            return shellUnquote(String(line.dropFirst(plainPrefix.count)))
        }
        if line.hasPrefix(exportPrefix) {
            return shellUnquote(String(line.dropFirst(exportPrefix.count)))
        }
    }
    return ""
}

func loadWeiboCookie() -> String {
    loadEnvValue("WEIBO_COOKIE")
}

func shellQuote(_ value: String) -> String {
    "'" + value.replacingOccurrences(of: "'", with: "'\"'\"'") + "'"
}

func saveEnvValue(_ key: String, _ value: String) {
    let sanitized = value
        .replacingOccurrences(of: "\r", with: "")
        .replacingOccurrences(of: "\n", with: "")
        .trimmingCharacters(in: .whitespacesAndNewlines)
    var lines: [String] = []
    if let text = try? String(contentsOfFile: envPath, encoding: .utf8) {
        lines = text.split(separator: "\n", omittingEmptySubsequences: false)
            .map(String.init)
            .filter { line in
                let trimmed = line.trimmingCharacters(in: .whitespaces)
                return !trimmed.hasPrefix("\(key)=") && !trimmed.hasPrefix("export \(key)=")
            }
    }
    if !sanitized.isEmpty {
        lines.append("\(key)=\(shellQuote(sanitized))")
    }
    let output = lines.filter { !$0.isEmpty }.joined(separator: "\n") + "\n"
    writePrivateText(output, to: envPath)
}

func saveWeiboCookie(_ cookie: String) {
    saveEnvValue("WEIBO_COOKIE", cookie)
}

func loadAccountRows(path: String, platform: String, defaultCookieEnv: String) -> [WeiboAccount] {
    guard let data = try? Data(contentsOf: URL(fileURLWithPath: path)),
          let rows = try? JSONSerialization.jsonObject(with: data) as? [[String: Any]] else {
        return []
    }
    return rows.compactMap { row in
        let uid = (row["uid"] as? String) ?? (row["user_id"] as? String)
        guard let uid, !uid.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return nil
        }
        return WeiboAccount(
            platform: row["platform"] as? String ?? platform,
            uid: uid,
            screenName: row["screen_name"] as? String ?? uid,
            enabled: row["enabled"] as? Bool ?? true,
            cookieEnv: row["cookie_env"] as? String ?? defaultCookieEnv
        )
    }
}

func loadAccountsConfig() -> [WeiboAccount] {
    loadAccountRows(path: accountsConfigPath, platform: "weibo", defaultCookieEnv: "WEIBO_COOKIE")
    + loadAccountRows(path: xueqiuAccountsConfigPath, platform: "xueqiu", defaultCookieEnv: "XUEQIU_COOKIE")
}

func absoluteServicePath(_ path: String) -> String {
    if path.hasPrefix("/") {
        return path
    }
    return "\(serviceDir)/\(path)"
}

func htmlEscape(_ text: String) -> String {
    text
        .replacingOccurrences(of: "&", with: "&amp;")
        .replacingOccurrences(of: "<", with: "&lt;")
        .replacingOccurrences(of: ">", with: "&gt;")
        .replacingOccurrences(of: "\"", with: "&quot;")
        .replacingOccurrences(of: "'", with: "&#39;")
}

func inlineMarkdown(_ text: String) -> String {
    var output = htmlEscape(text)
    let linkPattern = #"\[([^\]]+)\]\((https?://[^)\s"']+)\)"#
    if let regex = try? NSRegularExpression(pattern: linkPattern) {
        let range = NSRange(output.startIndex..<output.endIndex, in: output)
        output = regex.stringByReplacingMatches(
            in: output,
            range: range,
            withTemplate: #"<a href="$2">$1</a>"#
        )
    }
    return output
}

func markdownToHTML(_ markdown: String) -> String {
    let lines = markdown.components(separatedBy: .newlines)
    var html: [String] = []
    var paragraph: [String] = []
    var inList = false
    var inOrderedList = false
    var inBlockquote = false
    var inCode = false

    func closeParagraph() {
        if !paragraph.isEmpty {
            html.append("<p>\(paragraph.joined(separator: "<br>"))</p>")
            paragraph.removeAll()
        }
    }
    func closeList() {
        if inList {
            html.append("</ul>")
            inList = false
        }
        if inOrderedList {
            html.append("</ol>")
            inOrderedList = false
        }
    }
    func closeBlockquote() {
        if inBlockquote {
            html.append("</blockquote>")
            inBlockquote = false
        }
    }

    var index = 0
    while index < lines.count {
        let rawLine = lines[index]
        let line = rawLine.trimmingCharacters(in: .whitespaces)

        if line.hasPrefix("```") {
            closeParagraph()
            closeList()
            closeBlockquote()
            if inCode {
                html.append("</code></pre>")
                inCode = false
            } else {
                html.append("<pre><code>")
                inCode = true
            }
            index += 1
            continue
        }

        if inCode {
            html.append(htmlEscape(rawLine))
            index += 1
            continue
        }

        if line.isEmpty {
            closeParagraph()
            closeList()
            closeBlockquote()
            index += 1
            continue
        }

        if line.contains("|"),
           index + 1 < lines.count,
           lines[index + 1].trimmingCharacters(in: .whitespaces).replacingOccurrences(of: " ", with: "").contains("|---") {
            closeParagraph()
            closeList()
            closeBlockquote()
            let headers = line.split(separator: "|", omittingEmptySubsequences: false)
                .map { String($0).trimmingCharacters(in: .whitespaces) }
                .filter { !$0.isEmpty }
            html.append("<div class=\"table-wrap\"><table><thead><tr>")
            for header in headers {
                html.append("<th>\(inlineMarkdown(header))</th>")
            }
            html.append("</tr></thead><tbody>")
            index += 2
            while index < lines.count {
                let rowLine = lines[index].trimmingCharacters(in: .whitespaces)
                if rowLine.isEmpty || !rowLine.contains("|") {
                    break
                }
                let cells = rowLine.split(separator: "|", omittingEmptySubsequences: false)
                    .map { String($0).trimmingCharacters(in: .whitespaces) }
                    .filter { !$0.isEmpty }
                html.append("<tr>")
                for cell in cells {
                    html.append("<td>\(inlineMarkdown(cell))</td>")
                }
                html.append("</tr>")
                index += 1
            }
            html.append("</tbody></table></div>")
            continue
        }

        if line.hasPrefix("#") {
            closeParagraph()
            closeList()
            closeBlockquote()
            let level = min(line.prefix { $0 == "#" }.count, 3)
            let text = line.dropFirst(level).trimmingCharacters(in: .whitespaces)
            html.append("<h\(level)>\(inlineMarkdown(text))</h\(level)>")
            index += 1
            continue
        }

        if line.hasPrefix(">") {
            closeParagraph()
            closeList()
            if !inBlockquote {
                html.append("<blockquote>")
                inBlockquote = true
            }
            let text = line.dropFirst().trimmingCharacters(in: .whitespaces)
            html.append("<p>\(inlineMarkdown(String(text)))</p>")
            index += 1
            continue
        }

        if line.hasPrefix("- ") {
            closeParagraph()
            closeBlockquote()
            if !inList {
                closeList()
                html.append("<ul>")
                inList = true
            }
            html.append("<li>\(inlineMarkdown(String(line.dropFirst(2))))</li>")
            index += 1
            continue
        }

        if let dot = line.firstIndex(of: "."),
           let number = Int(line[..<dot]),
           number > 0 {
            closeParagraph()
            closeBlockquote()
            if !inOrderedList {
                closeList()
                html.append("<ol>")
                inOrderedList = true
            }
            let text = line[line.index(after: dot)...].trimmingCharacters(in: .whitespaces)
            html.append("<li>\(inlineMarkdown(text))</li>")
            index += 1
            continue
        }

        closeList()
        closeBlockquote()
        paragraph.append(inlineMarkdown(rawLine))
        index += 1
    }

    closeParagraph()
    closeList()
    closeBlockquote()
    if inCode {
        html.append("</code></pre>")
    }
    return html.joined(separator: "\n")
}

func renderedMarkdownPage(_ markdown: String) -> String {
    """
    <!doctype html>
    <html>
    <head>
      <meta charset="utf-8">
      <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src https: data:;">
      <style>
        :root {
          color-scheme: dark;
          --bg: #1c1a17;
          --card: #24211d;
          --line: #38332c;
          --text: #f3ede3;
          --muted: #b3aa9d;
          --accent: #e5b268;
          --accent-soft: rgba(229, 178, 104, 0.14);
        }
        * { box-sizing: border-box; }
        html { background: var(--bg); }
        body {
          margin: 0 auto;
          max-width: 900px;
          padding: 26px 32px 44px;
          font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", sans-serif;
          font-size: 14px;
          line-height: 1.7;
          color: var(--text);
          background: var(--bg);
          -webkit-font-smoothing: antialiased;
        }
        h1 {
          font-size: 22px;
          font-weight: 700;
          letter-spacing: -0.2px;
          margin: 0 0 18px;
          padding-bottom: 10px;
          border-bottom: 1px solid var(--line);
          color: #faf5ec;
        }
        h2 {
          font-size: 17px;
          font-weight: 700;
          margin: 28px 0 12px;
          padding-left: 10px;
          border-left: 3px solid var(--accent);
          color: #faf5ec;
        }
        h3 {
          font-size: 15px;
          font-weight: 600;
          margin: 20px 0 8px;
          color: #f0e4d0;
        }
        p { margin: 8px 0 13px; }
        a { color: var(--accent); text-decoration: none; border-bottom: 1px solid rgba(229, 178, 104, 0.35); }
        a:hover { border-bottom-color: var(--accent); }
        ul, ol { margin: 8px 0 14px 1.45em; padding: 0; }
        li { margin: 6px 0; }
        blockquote {
          margin: 14px 0;
          padding: 10px 16px;
          border-left: 3px solid var(--accent);
          background: var(--card);
          border-radius: 0 8px 8px 0;
          color: #e6dfd4;
        }
        pre {
          overflow: auto;
          padding: 14px 16px;
          border-radius: 10px;
          border: 1px solid var(--line);
          background: var(--card);
        }
        code {
          font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
          font-size: 12.5px;
          background: var(--accent-soft);
          padding: 1px 5px;
          border-radius: 4px;
        }
        pre code { background: transparent; padding: 0; }
        hr { border: 0; border-top: 1px solid var(--line); margin: 22px 0; }
        .table-wrap {
          overflow-x: auto;
          margin: 16px 0 20px;
          border-radius: 10px;
          border: 1px solid var(--line);
        }
        table { border-collapse: collapse; width: 100%; min-width: 720px; font-size: 13px; }
        th, td { border-bottom: 1px solid var(--line); padding: 9px 12px; vertical-align: top; text-align: left; }
        th { background: #28241f; font-weight: 600; color: #e9decb; }
        td { background: var(--bg); }
        tbody tr:nth-child(even) td { background: #201d1a; }
        tbody tr:last-child td { border-bottom: 0; }
      </style>
    </head>
    <body>
    \(markdownToHTML(markdown))
    </body>
    </html>
    """
}

func latestValuationReport(suffix: String) -> [String: Any]? {
    guard let files = try? FileManager.default.contentsOfDirectory(atPath: valuationReportDir) else {
        return nil
    }
    let matching = files.filter { $0.hasSuffix("_\(suffix).json") }.sorted()
    guard let name = matching.last,
          let data = try? Data(contentsOf: URL(fileURLWithPath: "\(valuationReportDir)/\(name)")),
          let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
        return nil
    }
    return object
}

func valuationNumber(_ value: Any?, digits: Int = 1, percent: Bool = false) -> String {
    guard let number = value as? NSNumber else { return "—" }
    let raw = number.doubleValue * (percent ? 100.0 : 1.0)
    return String(format: "%.*f%@", digits, raw, percent ? "%" : "")
}

func valuationPercentileClass(_ value: Any?) -> String {
    guard let number = value as? NSNumber else { return "muted" }
    if number.doubleValue < 30 { return "low" }
    if number.doubleValue > 70 { return "high" }
    return "mid"
}

func valuationTrend(_ state: String) -> (String, String) {
    switch state {
    case "persistent_up": return ("上升延续", "up")
    case "persistent_down": return ("下跌延续", "down")
    case "rebound_or_mixed_up": return ("反弹/转强", "mixed")
    case "weakening_or_mixed_down": return ("走弱/震荡", "mixed")
    default: return ("数据不足", "muted")
    }
}

func valuationTable(report: [String: Any]?, title: String, subtitle: String, sectionID: String) -> String {
    guard let report,
          let metadata = report["metadata"] as? [String: Any],
          let rows = report["sectors"] as? [[String: Any]] else {
        return """
        <section class="panel"><div class="section-head"><div><h2>\(htmlEscape(title))</h2>
        <p>\(htmlEscape(subtitle))</p></div><span class="badge muted">暂无数据</span></div></section>
        """
    }
    let reportDate = metadata["report_date"] as? String ?? "—"
    let quality = metadata["quality_status"] as? String ?? "unknown"
    let body = rows.map { item -> String in
        let valuation = item["valuation"] as? [String: Any] ?? [:]
        let valuationBasis = valuation["valuation_basis"] as? [String] ?? []
        let percentiles = valuation["percentiles"] as? [String: Any] ?? [:]
        let pePercentiles = percentiles["pe_ttm"] as? [String: Any] ?? [:]
        let position = item["position"] as? [String: Any] ?? [:]
        let timeToHigh = item["time_to_high"] as? [String: Any] ?? [:]
        let diagnostics = item["model_diagnostics"] as? [String: Any] ?? [:]
        let sensitivity = diagnostics["window_sensitivity"] as? [String: Any] ?? [:]
        let walkForward = diagnostics["walk_forward"] as? [String: Any] ?? [:]
        let predictiveValidity = diagnostics["predictive_validity"] as? String ?? "unvalidated"
        let ownConfirmed = timeToHigh["confirmed_high"] as? [String: Any] ?? [:]
        let supplementalPool = ownConfirmed["supplemental_pool"] as? [String: Any] ?? [:]
        let ownStatus = ownConfirmed["status"] as? String ?? "unknown"
        let usingPooledHigh = ownStatus != "ok" && supplementalPool["status"] as? String == "ok"
        let confirmed = usingPooledHigh ? supplementalPool : ownConfirmed
        let ownForwardReturn = ownConfirmed["forward_return_6m"] as? [String: Any] ?? [:]
        let pooledForwardReturn = supplementalPool["forward_return_6m"] as? [String: Any] ?? [:]
        let usingPooledForward = ownForwardReturn["status"] as? String != "ok" && pooledForwardReturn["status"] as? String == "ok"
        let forwardReturn = usingPooledForward ? pooledForwardReturn : ownForwardReturn
        let robustForecast = item["robust_forecast_6m"] as? [String: Any] ?? [:]
        let pathRisk = robustForecast["path_risk"] as? [String: Any] ?? [:]
        let probabilities = confirmed["probabilities"] as? [String: Any] ?? [:]
        let probabilityIntervals = confirmed["probability_95ci"] as? [String: Any] ?? [:]
        let status = confirmed["status"] as? String ?? "unknown"
        let median: String
        if status == "insufficient_history" {
            median = "样本不足"
        } else if let days = confirmed["median_days"] as? NSNumber {
            median = "\(days.intValue)日"
        } else {
            let threeYear = valuationNumber(probabilities["756"], digits: 1, percent: true)
            median = "未达50%<small>3年累计 \(threeYear)</small>"
        }
        let probability: String
        if status == "insufficient_history" {
            probability = "样本不足"
        } else {
            let point = valuationNumber(probabilities["252"], digits: 1, percent: true)
            if let interval = probabilityIntervals["252"] as? [NSNumber], interval.count == 2 {
                let scope = usingPooledHigh ? " · 市场年度池" : ""
                probability = "\(point)<small>95%区间 \(valuationNumber(interval[0], digits: 0, percent: true))–\(valuationNumber(interval[1], digits: 0, percent: true))\(scope)</small>"
            } else {
                probability = point
            }
        }
        let pe10 = pePercentiles["10y"]
        let pe5 = pePercentiles["5y"]
        let confidence = confirmed["confidence_grade"] as? String ?? "—"
        let confidenceText = ["high": "高", "medium": "中", "low": "低", "unavailable": "不足"][confidence] ?? confidence
        let seriesKind = position["return_series_kind"] as? String ?? "—"
        let sourceText = seriesKind == "official_total_return" ? "官方全收益" : "ETF复权代理"
        let droppedRows = (position["dropped_disconnected_rows"] as? NSNumber)?.intValue ?? 0
        let sourceDetail = droppedRows > 0 ? "\(sourceText) · 已切连续段" : sourceText
        let trend = valuationTrend(position["trend_state"] as? String ?? "unknown")
        let cnRegime = item["cn_drawdown_regime"] as? [String: Any] ?? [:]
        let cnRegimeStatus = cnRegime["status"] as? String ?? "not_applicable"
        let cnRegimeText: String
        let cnRegimeClass: String
        if cnRegimeStatus == "active" {
            let resolution = cnRegime["trend_resolution"] as? String ?? "unknown"
            let resolutionText = [
                "resolved_uptrend": "上升趋势已确认",
                "rebound_unconfirmed": "反弹待确认",
                "unresolved_down_or_range": "趋势未修复",
            ][resolution] ?? "状态未知"
            cnRegimeClass = resolution == "resolved_uptrend" ? "up" : resolution == "rebound_unconfirmed" ? "mixed" : "down"
            cnRegimeText = "<span class=\"trend \(cnRegimeClass)\">\(htmlEscape(cnRegime["label"] as? String ?? "深回撤修复期"))</span><small>6月收复前高 \(valuationNumber(cnRegime["recovery_6m_probability"], digits: 1, percent: true)) · \(resolutionText)</small>"
        } else if cnRegimeStatus == "inactive" {
            cnRegimeClass = "muted"
            cnRegimeText = "<span class=\"trend muted\">未触发</span><small>回撤浅于15%</small>"
        } else {
            cnRegimeClass = "muted"
            cnRegimeText = "<span class=\"trend muted\">不适用</span><small>仅A股</small>"
        }
        let episodes = (confirmed["episode_count"] as? NSNumber)?.intValue
        let conditionLevel = confirmed["condition_level"] as? String ?? ""
        let matchText = conditionLevel == "drawdown_exploratory"
            ? "同回撤探索"
            : conditionLevel.contains("trend") ? "趋势匹配" : "回撤匹配"
        let scopeText = usingPooledHigh ? "市场年度池" : matchText
        let sampleText = episodes.map { "\($0)阶段 · 等权 · \(scopeText)" } ?? "—"
        let forwardReturnText: String
        let forwardReturnClass: String
        if robustForecast["status"] as? String == "ok" {
            let expected = (robustForecast["expected_return"] as? NSNumber)?.doubleValue ?? 0
            forwardReturnClass = expected >= 0 ? "positive" : "negative"
            let interval80 = robustForecast["prediction_interval_80"] as? [NSNumber] ?? []
            let interval95 = robustForecast["prediction_interval_95"] as? [NSNumber] ?? []
            let champion = robustForecast["champion_model"] as? String ?? "unknown"
            let accepted = robustForecast["challenger_accepted"] as? Bool ?? false
            var detail = interval80.count == 2
                ? "80%区间 \(valuationNumber(interval80[0], digits: 1, percent: true))–\(valuationNumber(interval80[1], digits: 1, percent: true))"
                : "80%区间不可估"
            if interval95.count == 2 {
                detail += "<br>95%区间 \(valuationNumber(interval95[0], digits: 1, percent: true))–\(valuationNumber(interval95[1], digits: 1, percent: true))"
            }
            detail += accepted ? "<br>挑战模型通过 · \(htmlEscape(champion))" : "<br>复杂模型未胜出 · 回退历史基准"
            forwardReturnText = "\(valuationNumber(robustForecast["expected_return"], digits: 1, percent: true))<small>\(detail)</small>"
        } else if forwardReturn["status"] as? String == "ok" {
            let medianReturn = (forwardReturn["median"] as? NSNumber)?.doubleValue ?? 0
            forwardReturnClass = medianReturn >= 0 ? "positive" : "negative"
            var detail = "P25–P75 \(valuationNumber(forwardReturn["p25"], digits: 1, percent: true))–\(valuationNumber(forwardReturn["p75"], digits: 1, percent: true))"
            if let medianCI = forwardReturn["median_95ci"] as? [NSNumber], medianCI.count == 2 {
                detail += "<br>中位95%CI \(valuationNumber(medianCI[0], digits: 1, percent: true))–\(valuationNumber(medianCI[1], digits: 1, percent: true))"
            }
            if usingPooledForward { detail += "<br>市场年度池参考" }
            forwardReturnText = "\(valuationNumber(forwardReturn["median"], digits: 1, percent: true))<small>\(detail)</small>"
        } else {
            forwardReturnClass = "muted"
            forwardReturnText = "样本不足"
        }
        let pathRiskText: String
        if pathRisk["status"] as? String == "ok" {
            let riskModel = pathRisk["quantile_model"] as? String == "continuous_analog"
                ? "相似状态模型" : "自身历史基线"
            pathRiskText = "P10 \(valuationNumber(pathRisk["entry_adverse_p10"], digits: 1, percent: true))<small>跌超10%概率 \(valuationNumber(pathRisk["severe_drawdown_probability"], digits: 1, percent: true))<br>\(riskModel)</small>"
        } else {
            pathRiskText = "—<small>样本不足</small>"
        }
        let basisLabels = ["pe_ttm": "PE", "pb_lf": "PB", "ps_ttm": "PS", "dividend_yield_ttm": "股息率"]
        let basisText = valuationBasis.compactMap { basisLabels[$0] }.joined(separator: "+")
        let stability = sensitivity["stability_grade"] as? String ?? "unavailable"
        let windowText = ["high": "窗口稳定", "medium": "窗口敏感", "low": "窗口不稳定", "unavailable": "窗口不足"][stability] ?? stability
        let diagnosticClass: String
        let diagnosticText: String
        switch predictiveValidity {
        case "no_incremental_skill":
            diagnosticClass = "low"; diagnosticText = "未优于基准"
        case "positive_pseudo_walk_forward_research_only":
            diagnosticClass = "medium"; diagnosticText = "伪WF有增益"
        case "unavailable":
            diagnosticClass = "unavailable"; diagnosticText = "不可验证"
        default:
            diagnosticClass = "unavailable"; diagnosticText = "尚未验证"
        }
        let walkForwardText: String
        if walkForward["status"] as? String == "ok", let skill = walkForward["brier_skill_vs_unconditional"] as? NSNumber {
            walkForwardText = String(format: "WF skill %+.0f%%", skill.doubleValue * 100.0)
        } else {
            walkForwardText = "WF样本不足"
        }
        let peg = valuation["expected_peg"] as? [String: Any] ?? [:]
        let pegAvailable = peg["status"] as? String == "available"
        let pegValue = pegAvailable ? valuationNumber(peg["value"], digits: 2) : "不可得"
        let pegDetail = pegAvailable
            ? "TTM PE / 未来\(valuationNumber(peg["horizon_years"], digits: 0))年一致预期EPS年化增速\(valuationNumber(peg["growth_pct"], digits: 2))%；截至\(peg["growth_as_of_date"] as? String ?? "未记录")；\(peg["source"] as? String ?? "未记录")；仅供研究，不参与评分"
            : (peg["reason"] as? String ?? "此报告未记录可靠盈利预测")
        let historicalPEG = valuation["historical_peg"] as? [String: Any] ?? [:]
        let historicalStatus = historicalPEG["status"] as? String ?? "unavailable"
        let historicalValue = historicalStatus == "research_proxy" ? valuationNumber(historicalPEG["value"], digits: 2) : (historicalStatus == "not_applicable" ? "不适用" : "不可得")
        let historicalDetail = historicalStatus == "research_proxy" || historicalStatus == "not_applicable"
            ? "低置信度历史代理；隐含盈利同比\(valuationNumber(historicalPEG["growth_pct"], digits: 2))%；\(historicalPEG["as_of_date"] as? String ?? "未记录")对比\(historicalPEG["base_date"] as? String ?? "未记录")；\(historicalPEG["source"] as? String ?? "未记录")；非未来预测，不参与评分"
            : (historicalPEG["reason"] as? String ?? "此报告未记录历史PEG证据")
        return """
        <tr>
          <td class="name"><strong>\(htmlEscape(item["sector"] as? String ?? "—"))</strong><small>\(htmlEscape(item["index_id"] as? String ?? ""))</small></td>
          <td>\(valuationNumber(valuation["pe_ttm"], digits: 1))</td>
          <td>\(valuationNumber(valuation["pb_lf"], digits: 2))</td>
          <td style="min-width:180px;max-width:240px;white-space:normal">\(pegValue)<small>\(htmlEscape(pegDetail))</small></td>
          <td style="min-width:180px;max-width:240px;white-space:normal">\(historicalValue)<small>\(htmlEscape(historicalDetail))</small></td>
          <td><span class="pill \(valuationPercentileClass(pe5))">\(valuationNumber(pe5, digits: 1))%</span></td>
          <td><span class="pill \(valuationPercentileClass(pe10))">\(valuationNumber(pe10, digits: 1))%</span></td>
          <td><span class="pill \(valuationPercentileClass(valuation["valuation_score"]))">\(htmlEscape(valuation["valuation_label"] as? String ?? "—"))</span><small>\(htmlEscape(basisText.isEmpty ? "无有效指标" : basisText))</small></td>
          <td>\(valuationNumber(position["drawdown_from_ath"], digits: 1, percent: true))</td>
          <td><span class="trend \(trend.1)">\(trend.0)</span><small>20/60日</small></td>
          <td>\(cnRegimeText)</td>
          <td class="forward-return \(forwardReturnClass)">\(forwardReturnText)</td>
          <td>\(pathRiskText)</td>
          <td>\(probability)</td>
          <td>\(median)</td>
          <td><span class="confidence \(htmlEscape(confidence))">\(htmlEscape(confidenceText))</span><small>\(sampleText)</small></td>
          <td><span class="stability \(htmlEscape(diagnosticClass))">\(htmlEscape(diagnosticText))</span><small>\(htmlEscape(windowText)) · \(htmlEscape(walkForwardText))</small></td>
          <td><small>\(htmlEscape(item["trade_date"] as? String ?? reportDate))<br>\(sourceDetail)</small></td>
        </tr>
        """
    }.joined(separator: "\n")
    return """
    <section class="panel" id="\(htmlEscape(sectionID))">
      <div class="section-head"><div><h2>\(htmlEscape(title))</h2><p>\(htmlEscape(subtitle))</p></div>
      <span class="badge \(quality == "ok" ? "ok" : "warn")">\(quality == "ok" ? "研究数据正常" : "数据降级") · 回填口径 · \(htmlEscape(reportDate))</span></div>
      <div class="table-wrap"><table><thead><tr>
        <th>指数/行业</th><th>PE</th><th>PB</th><th>预期PEG</th><th>历史PEG（研究代理）</th><th>5年PE分位</th><th>10年PE分位</th>
        <th>可用指标估值</th><th>距前高</th><th>短期趋势</th><th>A股中周期修复</th><th>后续6月收益</th><th>6月路径风险</th><th>12月新高概率</th><th>等待中位数</th><th>创新高样本置信度</th><th>模型诊断</th><th>数据口径</th>
      </tr></thead><tbody>\(body)</tbody></table></div>
    </section>
    """
}

func valuationCollectionState() -> [String: Any] {
    guard let data = try? Data(contentsOf: URL(fileURLWithPath: "\(valuationReportDir)/latest_collection_status.json")),
          let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return [:] }
    return object
}

func valuationUpdateSummary(_ output: String) -> String {
    let state = valuationCollectionState()
    if output.contains("already running") { return "另一个指数更新正在运行，请等待完成" }
    if output.hasPrefix("Error:") { return "更新程序未能启动，请查看指数日志" }
    if output.contains("Error: command exited") {
        return state["summary"] as? String ?? "更新程序异常，请查看指数日志"
    }
    return state["summary"] as? String ?? "更新结束，请核对各市场数据状态"
}

func currentValuationReport(market: String, suffix: String, state: [String: Any]) -> [String: Any]? {
    let markets = state["markets"] as? [String: [String: Any]] ?? [:]
    guard let status = markets[market] else { return state.isEmpty ? latestValuationReport(suffix: suffix) : nil }
    let allowed = ["updated", "partial_updated", "previous_close_market_not_open"]
    guard allowed.contains(status["status"] as? String ?? ""), let day = status["trade_date"] as? String,
          let data = try? Data(contentsOf: URL(fileURLWithPath: "\(valuationReportDir)/\(day)_\(suffix).json")),
          var report = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
          (report["metadata"] as? [String: Any])?["report_date"] as? String == day else { return nil }
    if let ids = status["included_index_ids"] as? [String], let rows = report["sectors"] as? [[String: Any]] {
        report["sectors"] = rows.filter { ids.contains($0["index_id"] as? String ?? "") &&
            $0["market"] as? String == market && $0["trade_date"] as? String == day }
    }
    return report
}

func valuationDashboardPage() -> String {
    let collection = valuationCollectionState()
    let cnSectors = currentValuationReport(market: "CN", suffix: "cn", state: collection)
    let cnBroad = currentValuationReport(market: "CN_BROAD", suffix: "cn_broad", state: collection)
    let us = currentValuationReport(market: "US", suffix: "us", state: collection)
    let collectionMarkets = collection["markets"] as? [String: [String: Any]] ?? [:]
    let collectionLines = ["US", "CN_BROAD", "CN"].compactMap { market -> String? in
        guard let state = collectionMarkets[market] else { return nil }
        let labels = ["US": "美股", "CN_BROAD": "A股宽基", "CN": "A股行业"]
        let statusLabels = ["updated": "已更新", "partial_updated": "部分更新", "previous_close_market_not_open": "最近已完成收盘",
                            "failed_previous_data": "本次未获取", "stale_previous_data": "本次未取得所需交易日", "unavailable": "数据未获取", "calculation_failed": "行情已获取，计算异常"]
        let status = statusLabels[state["status"] as? String ?? ""] ?? "待更新"
        let counts = (state["success_count"] as? Int).map { " · 已获取\($0)/\(state["requested_count"] as? Int ?? 0)项" } ?? ""
        let errors = state["index_errors"] as? [String: [String: Any]] ?? [:]
        let reasons = errors.keys.sorted().map { identity in "\(errors[identity]?["name"] as? String ?? identity)：\(errors[identity]?["user_reason"] as? String ?? "数据缺失")" }.joined(separator: "；")
        let required = state["required_trade_date"] as? String ?? state["trade_date"] as? String ?? "未知"
        let session = state["session_context"] as? [String: Any] ?? [:]
        let sources = Set((state["index_sources"] as? [String: String] ?? [:]).values).sorted()
        let sourceText = (state["source"] as? String).map { " · 来源 " + $0 + " " + sources.joined(separator: "、") } ?? ""
        let sessionText = "\(session["label"] as? String ?? "") · \(session["timezone"] as? String ?? "")"
        return "<p><strong>\(htmlEscape(labels[market] ?? market))：\(htmlEscape(status + counts))</strong> · 所需收盘\(htmlEscape(required))<br>\(htmlEscape(sessionText + sourceText))<br>\(htmlEscape(reasons))</p>"
    }.joined()
    let collectionNotice = collection.isEmpty ? "" : "<div class=\"notice warn\"><strong>\(htmlEscape(collection["summary"] as? String ?? "本批数据状态"))</strong>\(collectionLines)<p>表格仅展示本批可用数据；缺失项不沿用旧数据。</p></div>"
    let reportGroups: [(String, [String: Any]?)] = [
        ("A股行业", cnSectors), ("A股宽基", cnBroad), ("美国宽基", us)
    ]
    let dates = [cnSectors, cnBroad, us].compactMap {
        ($0?["metadata"] as? [String: Any])?["report_date"] as? String
    }
    let latestDate = dates.max() ?? "暂无数据"
    let totalIndices = [cnSectors, cnBroad, us].reduce(0) { partial, report in
        partial + ((report?["sectors"] as? [[String: Any]])?.count ?? 0)
    }
    let degradedGroups = reportGroups.filter {
        (($0.1?["metadata"] as? [String: Any])?["quality_status"] as? String) != "ok"
    }
    let marketDates = reportGroups.map { label, report -> String in
        let metadata = report?["metadata"] as? [String: Any]
        let date = metadata?["report_date"] as? String ?? "缺失"
        let quality = metadata?["quality_status"] as? String == "ok" ? "正常" : "降级"
        return "<span>\(htmlEscape(label))：\(htmlEscape(date)) · \(quality)</span>"
    }.joined(separator: "")
    let dataNotice = degradedGroups.isEmpty ? "" : """
    <div class="notice warn"><strong>数据质量提醒</strong>：\(degradedGroups.map { htmlEscape($0.0) }.joined(separator: "、")) 存在缺失、陈旧或分段数据。相关结果仅作低置信度研究观察，不能因收益点估计较高而升级。</div>
    """
    let top5Section: String = {
        guard collection["stage"] as? String == "completed",
              let started = collection["started_at"] as? String,
              let slot = collection["delivery_slot"] as? String else { return "" }
        let file = slot == "morning" ? "latest_signals_morning.json" : "latest_signals.json"
        let url = URL(fileURLWithPath: valuationReportDir).appendingPathComponent(file)
        guard let data = try? Data(contentsOf: url),
              let digest = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let run = digest["collection_run"] as? [String: Any],
              run["started_at"] as? String == started,
              run["delivery_slot"] as? String == slot,
              let items = digest["top_opportunities"] as? [[String: Any]], !items.isEmpty else {
            return ""
        }
        let scopeLabel = htmlEscape(digest["scope_label"] as? String ?? "最新观察批次")
        let reportDateText = htmlEscape(digest["report_date"] as? String ?? latestDate)
        let cards = items.prefix(5).enumerated().map { idx, item -> String in
            let name = htmlEscape(item["name"] as? String ?? "—")
            let tier = htmlEscape(item["capital_growth_label"] as? String ?? "仅观察")
            let score = (item["opportunity_score"] as? NSNumber).map { String(format: "%.1f", $0.doubleValue) } ?? "—"
            let ret = (item["forward_6m_median_pct"] as? NSNumber).map { String(format: "%+.1f%%", $0.doubleValue) } ?? "—"
            let retClass = ((item["forward_6m_median_pct"] as? NSNumber)?.doubleValue ?? 0) >= 0 ? "positive" : "negative"
            let conf = item["ranking_confidence"] as? String ?? "low"
            let confText = ["high": "高置信度", "medium": "中置信度", "low": "低置信度", "unavailable": "不可用"][conf] ?? conf
            let risks = (item["risks"] as? [String])?.first ?? "仅作风险调整研究排序，非买入建议"
            return """
            <div class="top-card">
              <div class="top-card-head"><span class="rank-num">#\(idx + 1)</span><span class="confidence \(htmlEscape(conf))">\(htmlEscape(confText))</span></div>
              <strong class="top-name">\(name)</strong>
              <div class="top-tier">\(tier)</div>
              <div class="top-metrics"><span>稳健分 <b>\(score)</b></span><span class="forward-return \(retClass)">6M \(ret)</span></div>
              <p class="top-risk">风险：\(htmlEscape(risks))</p>
            </div>
            """
        }.joined(separator: "\n")
        return """
        <section class="panel top5-panel" id="top5-overview">
          <div class="section-head">
            <div><h2>风险调整观察 Top \(min(5, items.count)) 速览</h2><p>\(scopeLabel) · 截至 \(reportDateText) · 仅作研究观察与风险排序，不构成买入指令</p></div>
            <span class="badge muted">置信度与风险优先</span>
          </div>
          <div class="top5-grid">\(cards)</div>
        </section>
        """
    }()
    return """
    <!doctype html><html><head><meta charset="utf-8"><style>
    :root {
      color-scheme: dark;
      --bg:#151311;
      --panel:#1e1b18;
      --panel-2:#25211d;
      --line:#342f29;
      --text:#f5efe6;
      --muted:#aba195;
      --warm:#e5b268;
      --warm-soft:rgba(229,178,104,.14);
    }
    * { box-sizing:border-box; }
    html { scroll-behavior:smooth; background:var(--bg); }
    body { margin:0; padding:26px 28px 46px; background:var(--bg); color:var(--text); font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC",sans-serif; -webkit-font-smoothing:antialiased; }
    header { display:flex; justify-content:space-between; gap:24px; align-items:flex-end; margin-bottom:18px; }
    h1 { margin:0; font-size:27px; letter-spacing:-.4px; color:#faf5ec; }
    header p,.section-head p { margin:6px 0 0; color:var(--muted); font-size:12.5px; }
    .legend { display:flex; flex-wrap:wrap; justify-content:flex-end; gap:8px; align-items:center; color:var(--muted); font-size:12px; }
    .summary { display:grid; grid-template-columns:repeat(4,minmax(150px,1fr)); gap:12px; margin:0 0 16px; }
    .summary-card { padding:14px 16px; border:1px solid var(--line); border-radius:13px; background:linear-gradient(155deg,#24201c,#1b1815); }
    .summary-card small { display:block; margin:0 0 7px; color:var(--muted); }
    .summary-card strong { font-size:18px; color:#faf5ec; font-variant-numeric:tabular-nums; }
    .summary-card .market-dates { display:flex; flex-direction:column; gap:3px; font-size:12px; color:#e3dacd; font-variant-numeric:tabular-nums; }
    .notice { margin:0 0 14px; padding:11px 15px; border-radius:11px; font-size:12.5px; line-height:1.58; }
    .notice.warn { color:#f5d5a1; background:#342719; border:1px solid #5e4426; }
    .quick-nav { position:sticky; top:0; z-index:20; display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin:0 0 16px; padding:10px 14px; border:1px solid var(--line); border-radius:12px; background:rgba(21,19,17,.94); backdrop-filter:blur(12px); }
    .quick-nav span { color:var(--muted); font-size:12px; margin-right:4px; }
    .quick-nav a { color:#dfd6ca; text-decoration:none; padding:5px 11px; border-radius:8px; background:#27231e; border:1px solid transparent; font-size:12px; transition:all .15s ease; }
    .quick-nav a:hover { color:#fff; background:#332d26; border-color:rgba(229,178,104,.35); }
    .panel { background:var(--panel); border:1px solid var(--line); border-radius:15px; margin:0 0 18px; overflow:hidden; box-shadow:0 10px 28px rgba(0,0,0,.22); }
    .section-head { display:flex; justify-content:space-between; align-items:center; gap:12px; padding:17px 20px 14px; }
    h2 { margin:0; font-size:17px; color:#faf5ec; }
    .top5-grid { display:grid; grid-template-columns:repeat(5,minmax(170px,1fr)); gap:10px; padding:0 18px 18px; }
    .top-card { background:var(--panel-2); border:1px solid var(--line); border-radius:12px; padding:12px 13px; display:flex; flex-direction:column; gap:6px; }
    .top-card-head { display:flex; justify-content:space-between; align-items:center; }
    .rank-num { font-size:12px; font-weight:700; color:var(--warm); background:var(--warm-soft); padding:2px 7px; border-radius:999px; font-variant-numeric:tabular-nums; }
    .top-name { font-size:14px; color:#faf5ec; line-height:1.3; }
    .top-tier { font-size:11.5px; color:var(--muted); }
    .top-metrics { display:flex; justify-content:space-between; align-items:baseline; font-size:12px; padding-top:4px; border-top:1px solid rgba(255,255,255,.06); font-variant-numeric:tabular-nums; }
    .top-metrics b { color:#faf5ec; font-size:13.5px; }
    .top-risk { margin:0; font-size:11px; line-height:1.45; color:#d2c6b6; display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; }
    .badge,.pill,.confidence { display:inline-block; border-radius:999px; padding:3px 9px; font-size:11.5px; font-weight:500; white-space:nowrap; }
    .badge.ok { color:#89e2b3; background:#193829; } .badge.warn { color:#f7cf8b; background:#45321a; } .badge.muted { color:#bfb6aa; background:#2b2722; }
    .table-wrap { overflow-x:auto; border-top:1px solid var(--line); }
    table { width:100%; min-width:1880px; border-collapse:collapse; font-size:13px; font-variant-numeric:tabular-nums; }
    th { position:sticky; top:0; z-index:5; text-align:right; color:#c2b8aa; font-weight:600; padding:11px 12px; background:#1a1815; border-bottom:1px solid var(--line); white-space:nowrap; }
    th:first-child,td:first-child { position:sticky; left:0; z-index:6; text-align:left; padding-left:20px; background:#1e1b18; box-shadow:8px 0 14px rgba(0,0,0,.16); }
    th:first-child { z-index:8; background:#191714; }
    td { text-align:right; padding:12px; border-bottom:1px solid #2b2722; white-space:nowrap; }
    tbody tr:nth-child(even) td { background:#211e1a; } tbody tr:nth-child(even) td:first-child { background:#211e1a; }
    tbody tr:last-child td { border-bottom:0; }
    tbody tr:hover td,tbody tr:hover td:first-child { background:#292520; }
    td.name strong { display:block; font-size:13px; color:#faf5ec; } td small { display:block; margin-top:3px; } small { color:var(--muted); font-size:11px; }
    .pill.low { color:#78d9ab; background:#17392c; } .pill.mid { color:#dfd7cb; background:#34302a; } .pill.high { color:#f59b94; background:#462524; } .pill.muted { color:#b3aa9d; background:#2d2924; }
    .confidence.high { color:#7ee0ad; background:rgba(126,224,173,.12); } .confidence.medium { color:#f2c975; background:rgba(242,201,117,.12); } .confidence.low,.confidence.unavailable { color:#f29790; background:rgba(242,151,144,.12); }
    .trend { font-size:12px; font-weight:500; } .trend.up { color:#78d9ab; } .trend.down { color:#f2948d; } .trend.mixed { color:#f2c975; } .trend.muted { color:var(--muted); }
    .forward-return.positive { color:#78d9ab; font-weight:600; } .forward-return.negative { color:#f2948d; font-weight:600; } .forward-return.muted { color:var(--muted); }
    .stability.high { color:#78d9ab; } .stability.medium { color:#f2c975; } .stability.low,.stability.unavailable { color:#f2948d; }
    footer { color:var(--muted); font-size:12px; line-height:1.65; padding:6px 4px; }
    @media (max-width:1180px) { .top5-grid { grid-template-columns:repeat(3,minmax(170px,1fr)); } }
    @media (max-width:900px) { body { padding:20px 18px 36px; } header { align-items:flex-start; flex-direction:column; } .legend { justify-content:flex-start; } .summary { grid-template-columns:repeat(2,minmax(160px,1fr)); } .top5-grid { grid-template-columns:repeat(2,minmax(160px,1fr)); } }
    </style></head><body>
    <header><div><h1>指数估值监控</h1><p>当日估值、历史分位、距前高位置与条件创新高等待统计</p></div>
    <div class="legend"><span class="pill low">低于30%</span><span class="pill mid">30%–70%</span><span class="pill high">高于70%</span><span class="badge warn">研究回填数据</span><span>截至 \(htmlEscape(latestDate))</span></div></header>
    <div class="summary">
      <div class="summary-card"><small>覆盖范围</small><strong>\(totalIndices) 个指数</strong></div>
      <div class="summary-card"><small>各市场实际交易日</small><div class="market-dates">\(marketDates)</div></div>
      <div class="summary-card"><small>自动更新与推送</small><strong>早间补齐后发 · 20:00</strong></div>
      <div class="summary-card"><small>预测口径</small><strong>6个月 · 冠军模型</strong></div>
    </div>
    \(collectionNotice)
    \(dataNotice)
    <nav class="quick-nav"><span>快速定位</span>\(top5Section.isEmpty ? "" : "<a href=\"#top5-overview\">Top 5 速览</a>")<a href="#cn-broad">中国宽基</a><a href="#cn-sector">中国行业</a><a href="#us-broad">美国宽基</a></nav>
    \(top5Section)
    \(valuationTable(report: cnBroad, title: "中国宽基", subtitle: "沪深300、中证500、中证1000、创业板指、科创50", sectionID: "cn-broad"))
    \(valuationTable(report: cnSectors, title: "中国行业", subtitle: "11个中证800一级行业", sectionID: "cn-sector"))
    \(valuationTable(report: us, title: "美国宽基", subtitle: "道琼斯、标普500、纳斯达克100", sectionID: "us-broad"))
    <footer>当前历史估值来自供应商回填后的最新修订版本，并非严格的“当时可见”数据，只能用于研究。后续6月收益为126个交易日总收益；路径风险P10统计期间相对买入点的最大不利波动，避免期末收回掩盖中途大跌。模型优先匹配回撤、估值、趋势和波动，按实质回撤周期聚类，并显示样本外检验；路径模型未稳定胜出时回退自身历史基线。接近前高本身不直接扣分，只有高估值与趋势或路径风险共同恶化时才重点提示。A股中周期修复在距前高达到15%后触发。未通过稳定性和样本外检查的结果不应作为买入信号。</footer>
    </body></html>
    """
}


func accountDocuments() -> [AccountDocument] {
    guard let data = try? Data(contentsOf: URL(fileURLWithPath: statusFilePath)),
          let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
          let rows = object["accounts"] as? [[String: Any]] else {
        return loadAccountsConfig().map {
            AccountDocument(
                platform: $0.platform,
                uid: $0.uid,
                screenName: $0.screenName,
                ok: false,
                fetchOK: false,
                deliveryEnabled: false,
                deliveryOK: nil,
                pendingCount: 0,
                failedCount: 0,
                deliveryUnknownCount: 0,
                finishedAt: "-",
                error: "尚无运行状态",
                posts: "-",
                newPosts: "0",
                latestPostAt: "-",
                markdownPath: "",
                newPostsPath: "",
                latestPostPath: ""
            )
        }
    }

    return rows.map { row in
        AccountDocument(
            platform: row["platform"] as? String ?? "weibo",
            uid: row["uid"] as? String ?? "-",
            screenName: row["screen_name"] as? String ?? "未知账号",
            ok: (row["ok"] as? Bool) == true,
            fetchOK: (row["fetch_ok"] as? Bool) ?? ((row["ok"] as? Bool) == true),
            deliveryEnabled: (row["delivery_enabled"] as? Bool) == true,
            deliveryOK: row["delivery_ok"] as? Bool,
            pendingCount: (row["pending_count"] as? NSNumber)?.intValue ?? 0,
            failedCount: (row["failed_count"] as? NSNumber)?.intValue ?? 0,
            deliveryUnknownCount: (row["delivery_unknown_count"] as? NSNumber)?.intValue ?? 0,
            finishedAt: row["finished_at"] as? String ?? "-",
            error: row["error"] as? String,
            posts: row["posts"].map { "\($0)" } ?? "-",
            newPosts: row["new_posts"].map { "\($0)" } ?? "0",
            latestPostAt: row["latest_post_at"] as? String ?? "-",
            markdownPath: absoluteServicePath(row["markdown"] as? String ?? ""),
            newPostsPath: absoluteServicePath(row["new_posts_file"] as? String ?? ""),
            latestPostPath: absoluteServicePath(row["latest_post_file"] as? String ?? "")
        )
    }
}

// Serialise read-modify-write operations. Preserve custom fields and the other platform.
private let accountFileQueue = DispatchQueue(label: "account.files", qos: .utility)

func updateAccount(_ account: WeiboAccount) throws {
    let snow = account.platform == "xueqiu"
    let url = URL(fileURLWithPath: snow ? xueqiuAccountsConfigPath : accountsConfigPath)
    let original = try Data(contentsOf: url)
    guard var rows = try JSONSerialization.jsonObject(with: original) as? [[String: Any]] else {
        throw CocoaError(.fileReadCorruptFile)
    }
    let idKey = snow ? "user_id" : "uid"
    var ids = Set<String>()
    for index in rows.indices {
        let raw = rows[index][idKey] ?? rows[index]["uid"]
        let value = (raw as? String) ?? (raw as? NSNumber)?.stringValue ?? ""
        let id = value.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !id.isEmpty, ids.insert(id).inserted else {
            throw CocoaError(.fileReadCorruptFile)
        }
        if id == account.uid {
            rows[index]["screen_name"] = account.screenName
            rows[index]["enabled"] = account.enabled
            rows[index][idKey] = account.uid
        }
    }
    if !ids.contains(account.uid) {
        rows.append([idKey: account.uid, "platform": account.platform,
                     "screen_name": account.screenName, "enabled": account.enabled,
                     "cookie_env": account.cookieEnv])
    }
    let data = try JSONSerialization.data(withJSONObject: rows, options: [.prettyPrinted, .sortedKeys])
    let temporary = url.deletingLastPathComponent().appendingPathComponent(UUID().uuidString)
    guard FileManager.default.createFile(atPath: temporary.path, contents: data,
                                         attributes: [.posixPermissions: 0o600]) else {
        throw CocoaError(.fileWriteUnknown)
    }
    defer { try? FileManager.default.removeItem(at: temporary) }
    guard try Data(contentsOf: url) == original, rename(temporary.path, url.path) == 0 else {
        throw CocoaError(.fileWriteUnknown)
    }
}

func serviceStatus() -> (installed: Bool, enabled: Bool, lastExit: String, runInterval: String) {
    let output = run("/bin/launchctl", ["print", "gui/\(getuid())/\(serviceLabel)"])
    if output.contains("Could not find service") || output.contains("Bad request") {
        return (false, false, "未安装", "-")
    }

    let disabledOutput = run("/bin/launchctl", ["print-disabled", "gui/\(getuid())"])
    let disabledPattern = "\"\(serviceLabel)\" => disabled"
    let enabled = !disabledOutput.contains(disabledPattern)
    let isRunning = output.split(separator: "\n").contains {
        $0.trimmingCharacters(in: .whitespaces) == "state = running"
    }
    let lastExit: String
    if isRunning {
        lastExit = "后台服务：运行中"
    } else if let rawExit = output.split(separator: "\n").first(where: { $0.contains("last exit code") }) {
        lastExit = rawExit.trimmingCharacters(in: .whitespaces)
            .replacingOccurrences(of: "last exit code:", with: "上次退出状态：")
    } else {
        lastExit = "后台服务：已注册，等待下次启动"
    }
    let runInterval = output
        .split(separator: "\n")
        .first(where: { $0.contains("run interval") })?
        .trimmingCharacters(in: .whitespaces) ?? "run interval: 3600 seconds"
    return (true, enabled, lastExit, runInterval)
}

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate {
    private let statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let menu = NSMenu()
    private var timer: Timer?
    private var discoveryWindow: NSWindow?
    private let discoveryWebView = WKWebView(frame: .zero)
    private let discoveryStatusLabel = NSTextField(wrappingLabelWithString: "读取博主发现报告")
    private var discoveryTaskRunning = false
    private var discoveryProgressTimer: Timer?
    private var discoveryAuthors: [String: [String: Any]] = [:]
    private var discoveryRefreshGeneration = 0
    private var window: NSWindow?
    private let statusLabel = NSTextField(labelWithString: "")
    private let actionLabel = NSTextField(labelWithString: "")
    private let detailLabel = NSTextField(labelWithString: "")
    private let accountPopup = NSPopUpButton(frame: .zero, pullsDown: false)
    private let markdownWebView: WKWebView = {
        let configuration = WKWebViewConfiguration()
        configuration.defaultWebpagePreferences.allowsContentJavaScript = false
        return WKWebView(frame: .zero, configuration: configuration)
    }()
    private let markdownTextScrollView = NSScrollView()
    private let markdownTextView = NSTextView()
    private let previewBox = NSBox()
    private let bottomToolbar = NSView()
    private let intervalPopup = NSPopUpButton(frame: .zero, pullsDown: false)
    private let autoFeishuButton = NSButton(checkboxWithTitle: "动态自动发飞书", target: nil, action: nil)
    private var accountWindow: NSWindow?
    private let accountPlatformPopup = NSPopUpButton(frame: .zero, pullsDown: false)
    private let accountUidField = NSTextField()
    private let accountNameField = NSTextField()
    private let accountEnabledButton = NSButton(checkboxWithTitle: "启用监控", target: nil, action: nil)
    private let accountListView = NSTextView()
    private var cookieWindow: NSWindow?
    private let weiboCookieTextView = NSTextView()
    private let xueqiuCookieTextView = NSTextView()
    private var feishuWindow: NSWindow?
    private let feishuAppIDField = NSTextField()
    private let feishuAppSecretField = NSSecureTextField()
    private let feishuReceiverEmailField = NSTextField()
    private let feishuAutoSendButton = NSButton(checkboxWithTitle: "自动发送微博 / 雪球新动态", target: nil, action: nil)
    private var deepseekWindow: NSWindow?
    private let deepseekEnabledButton = NSButton(checkboxWithTitle: "启用 DeepSeek 分析", target: nil, action: nil)
    private let deepseekApiKeyField = NSSecureTextField()
    private let deepseekBaseURLField = NSTextField()
    private let deepseekModelField = NSTextField()
    private var fundWindow: NSWindow?
    private let fundWebView: WKWebView = {
        let configuration = WKWebViewConfiguration()
        configuration.defaultWebpagePreferences.allowsContentJavaScript = true
        return WKWebView(frame: .zero, configuration: configuration)
    }()
    private let fundStatusLabel = NSTextField(labelWithString: "公开规则与渠道待核实信息")
    private var isFundRefreshRunning = false
    private var valuationWindow: NSWindow?
    private let valuationWebView = WKWebView(frame: .zero)
    private let valuationStatusLabel = NSTextField(labelWithString: "")
    private var actionMessage = "状态每5分钟轻量刷新，也可随时手动刷新。退出状态程序不会影响后台定时服务。"
    private var isUpdatingIntervalPopup = false
    private var isUpdatingAccountPopup = false
    private var selectedAccountUID: String?
    private var lastMarkdownRenderKey = ""
    private var markdownLoadGeneration = 0
    private var cachedServiceStatus: (installed: Bool, enabled: Bool, lastExit: String, runInterval: String) =
        (false, false, "last exit code: 正在检查", "run interval: 正在检查")
    private var cachedMonitorSummary: (title: String, detail: String) = ("正在读取监控状态…", "")
    private var cachedScheduleInfo: (interval: Int, jitter: Int, line: String) = (60, 300, "监控间隔：正在读取")
    private var cachedFeishuAutoSend = false
    private var cachedDeepSeekEnabled = false
    private var cachedEmailHealth = "正在检查邮件交付…"
    private var cachedStdoutTail = "正在读取日志…"
    private var cachedAccountDocs: [AccountDocument] = []
    private var serviceStatusLoaded = false
    private var isRefreshingServiceStatus = false
    private var isServiceCommandRunning = false
    private var isManualFeishuSending = false
    private var valuationRefreshGeneration = 0
    private var isValuationUpdateRunning = false
    private var isValuationEmailRunning = false
    private var emailPreviewWindow: NSWindow?
    private var emailPreviewWebView: WKWebView?
    private var emailPreviewRequest: (path: String, calendarDate: String, recipient: String)?
    private let emailPreviewSendButton = NSButton(title: "发送邮件", target: nil, action: nil)
    private var emailSettingsWindow: NSWindow?
    private let smtpSenderField = NSTextField()
    private let smtpRecipientField = NSTextField()
    private let smtpHostField = NSTextField()
    private let smtpPortField = NSTextField()
    private let smtpSecurityPopup = NSPopUpButton(frame: .zero, pullsDown: false)
    private let smtpPasswordField = NSSecureTextField()
    private let smtpAutoButton = NSButton(checkboxWithTitle: "早间补齐后 / 20:00 自动发送", target: nil, action: nil)
    private let smtpStatusLabel = NSTextField(wrappingLabelWithString: "")
    private let smtpSaveButton = NSButton(title: "保存设置", target: nil, action: nil)
    private let smtpCheckButton = NSButton(title: "检查连接", target: nil, action: nil)
    private var isSMTPSettingsRunning = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        debugLog("applicationDidFinishLaunching")
        NSApplication.shared.setActivationPolicy(.regular)
        NSApplication.shared.appearance = NSAppearance(named: .darkAqua)
        buildApplicationMenu()
        if let iconURL = Bundle.main.url(forResource: "AppIcon", withExtension: "icns"),
           let appIcon = NSImage(contentsOf: iconURL) {
            NSApplication.shared.applicationIconImage = appIcon
        }
        if let button = statusItem.button {
            let statusIcon = NSImage(systemSymbolName: "doc.text.magnifyingglass", accessibilityDescription: "微博归档")
            statusIcon?.isTemplate = true
            button.image = statusIcon
            button.imagePosition = .imageLeft
            button.title = " 决策台"
            button.toolTip = "信息监控决策台"
        }
        statusItem.menu = menu
        buildWindow()
        buildAccountWindow()
        buildCookieWindow()
        buildFeishuWindow()
        buildDeepSeekWindow()
        buildValuationWindow()
        rebuildMenu()
        timer = Timer(timeInterval: 300, repeats: true) { [weak self] _ in
            self?.rebuildMenu()
        }
        if let timer { RunLoop.main.add(timer, forMode: .common) }
        showWindow()
        let args = ProcessInfo.processInfo.arguments
        if let index = args.firstIndex(of: "--audit-index-dashboard"), args.indices.contains(index + 1) {
            openValuationDashboard()
        }
        if args.contains("--audit-author-discovery") {
            openAuthorDiscovery()
        }
        if let index = args.firstIndex(of: "--preview-index-email"), args.indices.contains(index + 1) {
            // Read-only saved HTML preview for review and layout QA; cannot send a report.
            showEmailPreview(htmlPath: args[index + 1], draftPath: "", calendarDate: "", recipient: "预览模式", sender: "软件邮件模板", uncertainCount: 0)
            emailPreviewSendButton.isEnabled = false
        }
    }

    private func buildApplicationMenu() {
        let mainMenu = NSMenu()

        let appMenuItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(NSMenuItem(title: "退出信息监控决策台", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q"))
        appMenuItem.submenu = appMenu
        mainMenu.addItem(appMenuItem)

        let editMenuItem = NSMenuItem()
        let editMenu = NSMenu(title: "编辑")
        editMenu.addItem(NSMenuItem(title: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x"))
        editMenu.addItem(NSMenuItem(title: "复制", action: #selector(NSText.copy(_:)), keyEquivalent: "c"))
        editMenu.addItem(NSMenuItem(title: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v"))
        editMenu.addItem(NSMenuItem(title: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a"))
        editMenuItem.submenu = editMenu
        mainMenu.addItem(editMenuItem)

        NSApplication.shared.mainMenu = mainMenu
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showWindow()
        return true
    }

    private func refreshServiceStatusInBackground() {
        guard !isRefreshingServiceStatus else { return }
        isRefreshingServiceStatus = true
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let latest = serviceStatus()
            let summary = monitorSummary()
            let schedule = scheduleInfo()
            let feishuAuto = loadFeishuConfig().autoSendEnabled
            let deepseekOn = loadDeepSeekConfig().enabled
            let stdoutTail = readTail(stdoutLogPath, lines: 4)
            let docs = accountDocuments()
            let emailStatus = emailReviewText(details: false)
            DispatchQueue.main.async {
                guard let self else { return }
                self.cachedServiceStatus = latest
                self.cachedMonitorSummary = summary
                self.cachedScheduleInfo = schedule
                self.cachedFeishuAutoSend = feishuAuto
                self.cachedDeepSeekEnabled = deepseekOn
                self.cachedStdoutTail = stdoutTail
                self.cachedAccountDocs = docs
                self.cachedEmailHealth = emailStatus
                self.serviceStatusLoaded = true
                self.isRefreshingServiceStatus = false
                self.rebuildMenu(requestStatusRefresh: false)
            }
        }
    }

    private func rebuildMenu(requestStatusRefresh: Bool = true) {
        menu.removeAllItems()
        let status = cachedServiceStatus
        if !serviceStatusLoaded {
            statusLabel.stringValue = "微博归档：正在检查后台服务"
        } else if !status.installed {
            statusLabel.stringValue = "微博归档：定时服务未安装"
        } else if status.enabled {
            statusLabel.stringValue = "微博归档：自动运行已启用"
        } else {
            statusLabel.stringValue = "微博归档：自动运行已禁用"
        }
        if actionMessage.isEmpty {
            actionMessage = status.enabled ? "当前自动运行已开启。" : "当前自动运行已关闭。"
        }
        actionLabel.stringValue = actionMessage
        let summary = cachedMonitorSummary
        let schedule = cachedScheduleInfo
        let feishuStatus = cachedFeishuAutoSend ? "动态飞书推送：已开启" : "动态飞书推送：已关闭"
        let deepseekStatus = cachedDeepSeekEnabled ? "DeepSeek 分析：已开启" : "DeepSeek 分析：已关闭"
        detailLabel.stringValue = [
            status.lastExit,
            schedule.line,
            "\(feishuStatus)　　\(deepseekStatus)",
            summary.title
        ].joined(separator: "\n")
        autoFeishuButton.state = cachedFeishuAutoSend ? .on : .off
        selectInterval(schedule.interval)
        refreshAccountPopup()
        loadSelectedMarkdownIfNeeded()

        menu.addItem(disabled("内容监控模块"))
        menu.addItem(disabled(statusLabel.stringValue.replacingOccurrences(of: "微博归档：", with: "状态：")))
        menu.addItem(disabled(status.lastExit))
        menu.addItem(disabled(schedule.line))
        menu.addItem(NSMenuItem.separator())

        let stdoutTail = cachedStdoutTail
        for line in stdoutTail.split(separator: "\n").suffix(4) {
            menu.addItem(disabled(String(line)))
        }
        menu.addItem(NSMenuItem.separator())

        menu.addItem(item("立即运行一次", #selector(runNow)))
        menu.addItem(item("启用自动运行", #selector(enableService)))
        menu.addItem(item("停止并禁用自动运行", #selector(disableService)))
        menu.addItem(NSMenuItem.separator())
        menu.addItem(item("打开内容汇总", #selector(openReport)))
        menu.addItem(item("发送账号动态到飞书", #selector(sendSelectedMarkdownToFeishu)))
        menu.addItem(item("微博 / 雪球飞书设置", #selector(openFeishuConfig)))
        menu.addItem(NSMenuItem.separator())
        menu.addItem(disabled("指数估值模块 · 早间补齐后 / 20:00 邮件"))
        menu.addItem(disabled(cachedEmailHealth))
        menu.addItem(item("查看邮件交付与核实记录…", #selector(showEmailReviews)))
        menu.addItem(item("打开指数估值模块", #selector(openValuationDashboard)))
        menu.addItem(item("发送指数邮件", #selector(openAndSendValuationEmail)))
        menu.addItem(item("邮件设置（Gmail / SMTP）", #selector(openIndexEmailSettings)))
        menu.addItem(NSMenuItem.separator())
        menu.addItem(item("DeepSeek 配置", #selector(openDeepSeekConfig)))
        menu.addItem(item("平台 Cookie", #selector(openCookieConfig)))
        menu.addItem(item("打开日志文件夹", #selector(openLogs)))
        menu.addItem(item("刷新状态", #selector(refresh)))
        menu.addItem(NSMenuItem.separator())
        menu.addItem(item("退出状态程序", #selector(quit)))
        if requestStatusRefresh { refreshServiceStatusInBackground() }
    }

    private func buildWindow() {
        let windowBackground = NSColor(srgbRed: 0.09, green: 0.082, blue: 0.075, alpha: 1.0)
        let cardBackground = NSColor(srgbRed: 0.133, green: 0.122, blue: 0.108, alpha: 1.0)
        let cardBorder = NSColor(srgbRed: 0.22, green: 0.20, blue: 0.17, alpha: 1.0)
        let warmAccent = NSColor(srgbRed: 0.898, green: 0.698, blue: 0.408, alpha: 1.0)
        let softGreen = NSColor(srgbRed: 0.47, green: 0.85, blue: 0.67, alpha: 1.0)
        let primaryText = NSColor(srgbRed: 0.96, green: 0.937, blue: 0.902, alpha: 1.0)
        let secondaryText = NSColor(srgbRed: 0.675, green: 0.635, blue: 0.584, alpha: 1.0)

        let content = NSView(frame: NSRect(x: 0, y: 0, width: 980, height: 700))
        content.wantsLayer = true
        content.appearance = NSAppearance(named: .darkAqua)
        content.layer?.backgroundColor = windowBackground.cgColor

        let titleLabel = NSTextField(labelWithString: "信息监控决策台")
        titleLabel.frame = NSRect(x: 24, y: 650, width: 260, height: 30)
        titleLabel.autoresizingMask = [.minYMargin]
        titleLabel.font = NSFont.systemFont(ofSize: 23, weight: .bold)
        titleLabel.textColor = primaryText
        content.addSubview(titleLabel)

        let subtitleLabel = NSTextField(labelWithString: "内容监控 · 指数估值 · 博主发现 · 智能解读与推送")
        subtitleLabel.frame = NSRect(x: 25, y: 626, width: 460, height: 20)
        subtitleLabel.autoresizingMask = [.minYMargin]
        subtitleLabel.font = NSFont.systemFont(ofSize: 12.5)
        subtitleLabel.textColor = secondaryText
        content.addSubview(subtitleLabel)

        let moduleBar = NSBox(frame: NSRect(x: 24, y: 570, width: 932, height: 46))
        moduleBar.autoresizingMask = [.width, .minYMargin]
        moduleBar.boxType = .custom
        moduleBar.cornerRadius = 12
        moduleBar.borderWidth = 1
        moduleBar.borderColor = cardBorder
        moduleBar.fillColor = cardBackground
        content.addSubview(moduleBar)

        let activeModule = NSTextField(labelWithString: "●  微博 / 雪球监控")
        activeModule.frame = NSRect(x: 40, y: 583, width: 150, height: 20)
        activeModule.autoresizingMask = [.minYMargin]
        activeModule.font = NSFont.systemFont(ofSize: 13, weight: .semibold)
        activeModule.textColor = softGreen
        content.addSubview(activeModule)

        let valuationButton = NSButton(title: "打开指数估值模块  →", target: self, action: #selector(openValuationDashboard))
        valuationButton.frame = NSRect(x: 198, y: 577, width: 186, height: 32)
        valuationButton.autoresizingMask = [.minYMargin]
        valuationButton.bezelStyle = .rounded
        valuationButton.contentTintColor = warmAccent
        content.addSubview(valuationButton)

        let emailButton = NSButton(title: "发送指数邮件", target: self, action: #selector(openAndSendValuationEmail))
        emailButton.frame = NSRect(x: 394, y: 577, width: 148, height: 32)
        emailButton.autoresizingMask = [.minYMargin]
        emailButton.bezelStyle = .rounded
        emailButton.contentTintColor = warmAccent
        emailButton.toolTip = "重新采集指数数据，预览收件人和正文后发送邮件"
        content.addSubview(emailButton)

        let discoveryButton = NSButton(title: "博主发现  →", target: self, action: #selector(openAuthorDiscovery))
        discoveryButton.frame = NSRect(x: 552, y: 577, width: 126, height: 32)
        discoveryButton.autoresizingMask = [.minYMargin]
        discoveryButton.bezelStyle = .rounded
        content.addSubview(discoveryButton)

        let scheduleHint = NSTextField(labelWithString: "指数邮件：早间补齐后发 / 20:00")
        scheduleHint.frame = NSRect(x: 694, y: 583, width: 248, height: 20)
        scheduleHint.autoresizingMask = [.width, .minYMargin]
        scheduleHint.alignment = .right
        scheduleHint.font = NSFont.systemFont(ofSize: 12)
        scheduleHint.textColor = secondaryText
        content.addSubview(scheduleHint)

        statusLabel.frame = NSRect(x: 660, y: 652, width: 296, height: 24)
        statusLabel.autoresizingMask = [.minXMargin, .minYMargin]
        statusLabel.alignment = .right
        statusLabel.font = NSFont.systemFont(ofSize: 14, weight: .semibold)
        statusLabel.textColor = warmAccent
        content.addSubview(statusLabel)

        actionLabel.frame = NSRect(x: 26, y: 540, width: 928, height: 20)
        actionLabel.autoresizingMask = [.width, .minYMargin]
        actionLabel.font = NSFont.systemFont(ofSize: 12)
        actionLabel.textColor = secondaryText
        actionLabel.stringValue = actionMessage
        content.addSubview(actionLabel)

        let infoCard = NSBox(frame: NSRect(x: 24, y: 454, width: 932, height: 78))
        infoCard.autoresizingMask = [.width, .minYMargin]
        infoCard.boxType = .custom
        infoCard.cornerRadius = 12
        infoCard.borderWidth = 1
        infoCard.borderColor = cardBorder
        infoCard.fillColor = cardBackground
        content.addSubview(infoCard)

        detailLabel.frame = NSRect(x: 40, y: 462, width: 900, height: 62)
        detailLabel.autoresizingMask = [.width, .minYMargin]
        detailLabel.font = NSFont.systemFont(ofSize: 12)
        detailLabel.lineBreakMode = .byTruncatingMiddle
        detailLabel.maximumNumberOfLines = 4
        detailLabel.textColor = primaryText
        content.addSubview(detailLabel)

        let accountLabel = NSTextField(labelWithString: "浏览账号")
        accountLabel.frame = NSRect(x: 26, y: 414, width: 64, height: 24)
        accountLabel.autoresizingMask = [.minYMargin]
        accountLabel.font = NSFont.systemFont(ofSize: 12.5, weight: .medium)
        accountLabel.textColor = primaryText
        content.addSubview(accountLabel)

        accountPopup.frame = NSRect(x: 92, y: 410, width: 280, height: 30)
        accountPopup.autoresizingMask = [.minYMargin]
        accountPopup.target = self
        accountPopup.action = #selector(accountSelectionChanged)
        content.addSubview(accountPopup)

        let intervalLabel = NSTextField(labelWithString: "轮询间隔")
        intervalLabel.frame = NSRect(x: 392, y: 414, width: 64, height: 24)
        intervalLabel.autoresizingMask = [.minYMargin]
        intervalLabel.font = NSFont.systemFont(ofSize: 12.5, weight: .medium)
        intervalLabel.textColor = primaryText
        content.addSubview(intervalLabel)

        intervalPopup.frame = NSRect(x: 458, y: 410, width: 112, height: 30)
        intervalPopup.autoresizingMask = [.minYMargin]
        intervalPopup.addItems(withTitles: ["5分钟", "10分钟", "20分钟", "30分钟", "1小时"])
        intervalPopup.target = self
        intervalPopup.action = #selector(intervalChanged)
        content.addSubview(intervalPopup)

        let jitterLabel = NSTextField(labelWithString: "含 ±5 分钟随机抖动 · 下方直接阅读渲染摘要")
        jitterLabel.frame = NSRect(x: 582, y: 414, width: 374, height: 24)
        jitterLabel.autoresizingMask = [.width, .minYMargin]
        jitterLabel.alignment = .right
        jitterLabel.font = NSFont.systemFont(ofSize: 11.5)
        jitterLabel.textColor = secondaryText
        content.addSubview(jitterLabel)

        previewBox.frame = NSRect(x: 24, y: 102, width: 932, height: 296)
        previewBox.boxType = .custom
        previewBox.cornerRadius = 12
        previewBox.borderWidth = 1
        previewBox.borderColor = cardBorder
        previewBox.fillColor = NSColor(srgbRed: 0.11, green: 0.102, blue: 0.09, alpha: 1.0)
        content.addSubview(previewBox)

        markdownWebView.frame = previewBox.bounds.insetBy(dx: 1, dy: 1)
        markdownWebView.autoresizingMask = []
        markdownWebView.wantsLayer = true
        markdownWebView.layer?.cornerRadius = 7
        markdownWebView.layer?.masksToBounds = true
        markdownWebView.setValue(false, forKey: "drawsBackground")
        markdownWebView.navigationDelegate = self
        markdownWebView.isHidden = false
        previewBox.addSubview(markdownWebView)

        markdownTextScrollView.frame = previewBox.bounds.insetBy(dx: 1, dy: 1)
        markdownTextScrollView.autoresizingMask = []
        markdownTextScrollView.borderType = .noBorder
        markdownTextScrollView.hasVerticalScroller = true
        markdownTextScrollView.hasHorizontalScroller = false
        markdownTextScrollView.autohidesScrollers = true
        markdownTextScrollView.drawsBackground = true
        markdownTextScrollView.backgroundColor = NSColor(calibratedWhite: 0.12, alpha: 1.0)
        markdownTextScrollView.isHidden = true

        markdownTextView.frame = markdownTextScrollView.bounds
        markdownTextView.minSize = NSSize(width: 0, height: markdownTextScrollView.contentSize.height)
        markdownTextView.maxSize = NSSize(width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude)
        markdownTextView.isVerticallyResizable = true
        markdownTextView.isHorizontallyResizable = false
        markdownTextView.autoresizingMask = [.width]
        markdownTextView.textContainer?.containerSize = NSSize(width: markdownTextScrollView.contentSize.width, height: CGFloat.greatestFiniteMagnitude)
        markdownTextView.textContainer?.widthTracksTextView = true
        markdownTextView.isEditable = false
        markdownTextView.isSelectable = true
        markdownTextView.isRichText = true
        markdownTextView.textColor = NSColor(calibratedWhite: 0.92, alpha: 1.0)
        markdownTextView.backgroundColor = NSColor(calibratedWhite: 0.12, alpha: 1.0)
        markdownTextView.font = NSFont.systemFont(ofSize: 14)
        markdownTextView.textContainerInset = NSSize(width: 22, height: 18)
        markdownTextScrollView.documentView = markdownTextView
        previewBox.addSubview(markdownTextScrollView)

        bottomToolbar.frame = NSRect(x: 0, y: 0, width: 980, height: 92)
        bottomToolbar.wantsLayer = true
        bottomToolbar.layer?.backgroundColor = windowBackground.cgColor
        content.addSubview(bottomToolbar)

        let toolbarDivider = NSBox(frame: NSRect(x: 24, y: 90, width: 932, height: 1))
        toolbarDivider.autoresizingMask = [.width]
        toolbarDivider.boxType = .custom
        toolbarDivider.borderWidth = 0
        toolbarDivider.fillColor = cardBorder
        bottomToolbar.addSubview(toolbarDivider)

        let runButton = NSButton(title: "立即运行一次", target: self, action: #selector(runNow))
        runButton.frame = NSRect(x: 24, y: 48, width: 120, height: 32)
        runButton.bezelStyle = .rounded
        runButton.contentTintColor = warmAccent
        bottomToolbar.addSubview(runButton)

        let enableButton = NSButton(title: "启用监控", target: self, action: #selector(enableService))
        enableButton.frame = NSRect(x: 154, y: 48, width: 108, height: 32)
        enableButton.bezelStyle = .rounded
        bottomToolbar.addSubview(enableButton)

        let disableButton = NSButton(title: "禁用监控", target: self, action: #selector(disableService))
        disableButton.frame = NSRect(x: 272, y: 48, width: 108, height: 32)
        disableButton.bezelStyle = .rounded
        bottomToolbar.addSubview(disableButton)

        let reportButton = NSButton(title: "打开汇总", target: self, action: #selector(openReport))
        reportButton.frame = NSRect(x: 390, y: 48, width: 108, height: 32)
        reportButton.bezelStyle = .rounded
        bottomToolbar.addSubview(reportButton)

        let logsButton = NSButton(title: "打开日志", target: self, action: #selector(openLogs))
        logsButton.frame = NSRect(x: 508, y: 48, width: 108, height: 32)
        logsButton.bezelStyle = .rounded
        bottomToolbar.addSubview(logsButton)

        let configButton = NSButton(title: "账号管理", target: self, action: #selector(openAccountConfig))
        configButton.frame = NSRect(x: 836, y: 48, width: 120, height: 32)
        configButton.bezelStyle = .rounded
        configButton.autoresizingMask = [.minXMargin]
        bottomToolbar.addSubview(configButton)

        let sendFeishuButton = NSButton(title: "动态发飞书", target: self, action: #selector(sendSelectedMarkdownToFeishu))
        sendFeishuButton.frame = NSRect(x: 24, y: 12, width: 120, height: 32)
        sendFeishuButton.bezelStyle = .rounded
        bottomToolbar.addSubview(sendFeishuButton)

        let feishuConfigButton = NSButton(title: "飞书设置", target: self, action: #selector(openFeishuConfig))
        feishuConfigButton.frame = NSRect(x: 154, y: 12, width: 108, height: 32)
        feishuConfigButton.bezelStyle = .rounded
        bottomToolbar.addSubview(feishuConfigButton)

        let cookieButton = NSButton(title: "平台 Cookie", target: self, action: #selector(openCookieConfig))
        cookieButton.frame = NSRect(x: 272, y: 12, width: 108, height: 32)
        cookieButton.bezelStyle = .rounded
        bottomToolbar.addSubview(cookieButton)

        let deepseekButton = NSButton(title: "DeepSeek", target: self, action: #selector(openDeepSeekConfig))
        deepseekButton.frame = NSRect(x: 390, y: 12, width: 108, height: 32)
        deepseekButton.bezelStyle = .rounded
        bottomToolbar.addSubview(deepseekButton)

        autoFeishuButton.frame = NSRect(x: 512, y: 16, width: 140, height: 24)
        autoFeishuButton.target = self
        autoFeishuButton.action = #selector(toggleAutoFeishu)
        bottomToolbar.addSubview(autoFeishuButton)

        let quitButton = NSButton(title: "退出程序", target: self, action: #selector(quit))
        quitButton.frame = NSRect(x: 836, y: 12, width: 120, height: 32)
        quitButton.bezelStyle = .rounded
        quitButton.autoresizingMask = [.minXMargin]
        bottomToolbar.addSubview(quitButton)

        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 980, height: 700),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window?.title = "信息监控决策台 · 内容监控"
        window?.appearance = NSAppearance(named: .darkAqua)
        // This is the smallest layout verified to preserve all labels, controls,
        // preview content and toolbar spacing without clipping or overlap.
        window?.contentMinSize = NSSize(width: 980, height: 700)
        window?.isReleasedWhenClosed = false
        window?.contentView = content
        window?.delegate = self
        window?.center()
        layoutMainWindow()
    }

    @objc private func openAuthorDiscovery() {
        if discoveryWindow == nil {
            let content = NSView(frame: NSRect(x: 0, y: 0, width: 1000, height: 740))
            let tools = NSStackView()
            tools.orientation = .horizontal
            tools.spacing = 8
            let definitions: [(String, Selector, CGFloat)] = [
                ("发现候选", #selector(scanDiscovery), 108),
                ("DeepSeek评估", #selector(assessDiscovery), 130),
                ("添加主页", #selector(addDiscoveryAuthor), 100),
                ("刷新", #selector(refreshDiscovery), 64),
                ("停止", #selector(cancelDiscovery), 64),
                ("报告目录", #selector(openDiscoveryFolder), 100)]
            for (title, selector, width) in definitions {
                let button = NSButton(title: title, target: self, action: selector)
                button.bezelStyle = .rounded
                button.widthAnchor.constraint(equalToConstant: width).isActive = true
                tools.addArrangedSubview(button)
            }
            discoveryStatusLabel.font = NSFont.systemFont(ofSize: 12)
            discoveryStatusLabel.textColor = .secondaryLabelColor
            discoveryWebView.navigationDelegate = self
            for v in [tools, discoveryStatusLabel, discoveryWebView] as [NSView] {
                v.translatesAutoresizingMaskIntoConstraints = false
                content.addSubview(v)
            }
            NSLayoutConstraint.activate([
                tools.topAnchor.constraint(equalTo: content.topAnchor, constant: 14),
                tools.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 16),
                tools.trailingAnchor.constraint(lessThanOrEqualTo: content.trailingAnchor, constant: -16),
                discoveryStatusLabel.topAnchor.constraint(equalTo: tools.bottomAnchor, constant: 8),
                discoveryStatusLabel.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 18),
                discoveryStatusLabel.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -18),
                discoveryWebView.topAnchor.constraint(equalTo: discoveryStatusLabel.bottomAnchor, constant: 10),
                discoveryWebView.leadingAnchor.constraint(equalTo: content.leadingAnchor),
                discoveryWebView.trailingAnchor.constraint(equalTo: content.trailingAnchor),
                discoveryWebView.bottomAnchor.constraint(equalTo: content.bottomAnchor)
            ])
            let w = NSWindow(contentRect: content.frame, styleMask: [.titled, .closable, .resizable, .miniaturizable], backing: .buffered, defer: false)
            w.title = "博主发现 · 研究框架与证据"
            w.contentMinSize = NSSize(width: 700, height: 480)
            w.contentView = content
            w.isReleasedWhenClosed = false
            w.center()
            discoveryWindow = w
        }
        refreshDiscovery()
        discoveryWindow?.makeKeyAndOrderFront(nil)
        NSApplication.shared.activate(ignoringOtherApps: true)
    }

    @objc private func refreshDiscovery() {
        discoveryRefreshGeneration += 1
        let generation = discoveryRefreshGeneration
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let args = ProcessInfo.processInfo.arguments
            let previewIndex = args.firstIndex(of: "--discovery-preview")
            let previewPath = previewIndex.flatMap { args.indices.contains($0 + 1) ? args[$0 + 1] : nil }
            let path = previewPath ?? "\(discoveryDataDir)/latest.html"
            let page = (try? String(contentsOfFile: path, encoding: .utf8)) ?? "<html><meta charset='utf-8'><body style='font:16px -apple-system;padding:24px'><h1>博主发现</h1><p>点击顶部“发现候选”读取种子归档和关注／粉丝关系；随后点击“DeepSeek评估”。也可以先添加作者主页。</p></body></html>"
            var authors: [String: [String: Any]] = [:]
            if let data = try? Data(contentsOf: URL(fileURLWithPath: "\(discoveryDataDir)/latest.json")),
               let report = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                for key in ["seeds", "candidates"] {
                    for row in report[key] as? [[String: Any]] ?? [] {
                        if let id = row["key"] as? String { authors[id] = row }
                    }
                }
            }
            DispatchQueue.main.async {
                guard let self, generation == self.discoveryRefreshGeneration else { return }
                self.discoveryAuthors = authors
                self.discoveryWebView.loadHTMLString(page, baseURL: URL(fileURLWithPath: discoveryDataDir))
                if !self.discoveryTaskRunning { self.discoveryStatusLabel.stringValue = "手动发现与证据评估 · 共享DeepSeek配置 · 点击卡片查看原帖或设置试观察" }
            }
        }
    }

    private func discoveryCommand(_ arguments: [String]) {
        guard !discoveryTaskRunning else {
            discoveryStatusLabel.stringValue = "已有任务正在运行；可点击停止，或等待当前任务结束。"
            return
        }
        discoveryTaskRunning = true
        discoveryStatusLabel.stringValue = "正在处理，进度会显示在这里…"
        discoveryProgressTimer = Timer.scheduledTimer(withTimeInterval: 3, repeats: true) { [weak self] _ in
            DispatchQueue.global(qos: .utility).async {
                let data = try? Data(contentsOf: URL(fileURLWithPath: "\(discoveryDataDir)/status.json"))
                let status = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
                let message = status?["message"] as? String
                DispatchQueue.main.async {
                    if let self, self.discoveryTaskRunning, let message { self.discoveryStatusLabel.stringValue = message }
                }
            }
        }
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let output = run("/usr/bin/python3", ["\(discoveryRuntimeDir)/discovery_cli.py"] + arguments)
            DispatchQueue.main.async {
                guard let self else { return }
                self.discoveryTaskRunning = false
                self.discoveryProgressTimer?.invalidate()
                self.discoveryProgressTimer = nil
                self.refreshDiscovery()
                self.discoveryStatusLabel.stringValue = output.trimmingCharacters(in: .whitespacesAndNewlines)
            }
        }
    }

    @objc private func scanDiscovery() { discoveryCommand(["scan"]) }
    @objc private func assessDiscovery() { discoveryCommand(["assess"]) }
    @objc private func openDiscoveryFolder() { NSWorkspace.shared.open(URL(fileURLWithPath: discoveryDataDir)) }

    @objc private func cancelDiscovery() {
        DispatchQueue.global(qos: .utility).async {
            try? "stop".write(toFile: "\(discoveryDataDir)/cancel", atomically: true, encoding: .utf8)
        }
        discoveryStatusLabel.stringValue = "已请求停止，等待当前有界请求结束。"
    }

    @objc private func addDiscoveryAuthor() {
        let alert = NSAlert()
        alert.messageText = "添加待研究作者"
        alert.informativeText = "填写含数字ID的微博／雪球主页，或 weibo:123 / xueqiu:123。添加后会进入候选池。"
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 420, height: 26))
        alert.accessoryView = field
        alert.addButton(withTitle: "添加候选")
        alert.addButton(withTitle: "取消")
        if alert.runModal() == .alertFirstButtonReturn { discoveryCommand(["add", "--value", field.stringValue]) }
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = navigationAction.request.url else { decisionHandler(.allow); return }
        if webView !== discoveryWebView {
            if navigationAction.navigationType == .linkActivated {
                decisionHandler(.cancel)
                if ["http", "https"].contains(url.scheme ?? "") {
                    NSWorkspace.shared.open(url)
                }
                return
            }
            let allowedNonClick = ["about", "file", "data"].contains(url.scheme ?? "")
            decisionHandler(allowedNonClick ? .allow : .cancel)
            return
        }
        if url.scheme == "discovery" {
            decisionHandler(.cancel)
            let values = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems ?? []
            guard let key = values.first(where: { $0.name == "key" })?.value,
                  let verb = values.first(where: { $0.name == "action" })?.value,
                  let author = discoveryAuthors[key] else { return }
            if verb == "enroll" {
                openAccountConfig()
                accountPlatformPopup.selectItem(withTitle: author["platform"] as? String == "xueqiu" ? "雪球" : "微博")
                accountUidField.stringValue = author["uid"] as? String ?? ""
                accountNameField.stringValue = author["name"] as? String ?? ""
                accountEnabledButton.state = .off
                actionMessage = "已填入候选作者。请核对后保存，并自行选择是否启用监控。"
                rebuildMenu()
            } else if ["observe", "dismiss", "known", "reset", "interest", "priority", "tracking", "exclude"].contains(verb) {
                discoveryCommand(["feedback", "--key", key, "--value", verb])
            }
            return
        }
        if ["http", "https"].contains(url.scheme ?? "") {
            decisionHandler(.cancel)
            if ["weibo.com", "m.weibo.cn", "xueqiu.com"].contains(url.host ?? "") { NSWorkspace.shared.open(url) }
            return
        }
        decisionHandler(url.scheme == "about" || url.scheme == "file" ? .allow : .cancel)
    }

    private func auditAuthorDiscovery(at path: String, sizes: [NSSize], results: [[String: Any]]) {
        guard let window = discoveryWindow, let content = window.contentView else { return }
        guard let size = sizes.first else {
            DispatchQueue.global(qos: .utility).async {
                let payload: [String: Any] = ["checks": results, "all_passed": results.allSatisfy { $0["passed"] as? Bool == true }, "renderer": "native_AppKit_and_WKWebView"]
                if let data = try? JSONSerialization.data(withJSONObject: payload, options: [.prettyPrinted, .sortedKeys]) { try? data.write(to: URL(fileURLWithPath: path), options: .atomic) }
                DispatchQueue.main.async { NSApplication.shared.terminate(nil) }
            }
            return
        }
        window.setContentSize(size)
        content.layoutSubtreeIfNeeded()
        let toolbar = content.subviews.compactMap { $0 as? NSStackView }.first
        let buttons = toolbar?.arrangedSubviews ?? []
        let buttonsVisible = buttons.count == 6 && buttons.allSatisfy { v in
            let rect = content.convert(v.bounds, from: v)
            return content.bounds.contains(rect) && !rect.intersects(self.discoveryWebView.frame)
        }
        discoveryWebView.evaluateJavaScript("document.querySelectorAll('details').forEach(e=>e.open=true); JSON.stringify({width:innerWidth,documentWidth:document.documentElement.scrollWidth,cards:document.querySelectorAll('.card').length,scrolling:document.scrollingElement.scrollHeight>innerHeight,tableScroll:[...document.querySelectorAll('.table-wrap')].every(e=>e.scrollWidth>e.clientWidth),evidence:document.querySelectorAll('blockquote').length})") { [weak self] raw, error in
            guard let self else { return }
            let metrics = ((raw as? String)?.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }) ?? [:]
            let noOverflow = (metrics["documentWidth"] as? Double ?? 1) <= (metrics["width"] as? Double ?? 0) + 1
            let passed = buttonsVisible && noOverflow && self.discoveryWebView.frame.height > 200 && error == nil
            let result: [String: Any] = ["width": size.width, "height": size.height, "buttons_visible": buttonsVisible, "web_metrics": metrics, "passed": passed]
            self.auditAuthorDiscovery(at: path, sizes: Array(sizes.dropFirst()), results: results + [result])
        }
    }

    private func buildValuationWindow() {
        let width: CGFloat = 1400
        let height: CGFloat = 820
        let sidebarWidth: CGFloat = 246
        let warmBg = NSColor(srgbRed: 0.082, green: 0.075, blue: 0.067, alpha: 1.0)
        let sidebarBg = NSColor(srgbRed: 0.11, green: 0.10, blue: 0.09, alpha: 1.0)
        let cardBg = NSColor(srgbRed: 0.145, green: 0.132, blue: 0.118, alpha: 1.0)
        let borderCol = NSColor(srgbRed: 0.22, green: 0.20, blue: 0.175, alpha: 1.0)
        let warmAccent = NSColor(srgbRed: 0.898, green: 0.698, blue: 0.408, alpha: 1.0)
        let content = NSView(frame: NSRect(x: 0, y: 0, width: width, height: height))
        content.wantsLayer = true
        content.layer?.backgroundColor = warmBg.cgColor

        let sidebar = NSView(frame: NSRect(x: 0, y: 0, width: sidebarWidth, height: height))
        sidebar.autoresizingMask = [.height]
        sidebar.wantsLayer = true
        sidebar.layer?.backgroundColor = sidebarBg.cgColor
        content.addSubview(sidebar)

        let sidebarRule = NSBox(frame: NSRect(x: sidebarWidth - 1, y: 0, width: 1, height: height))
        sidebarRule.autoresizingMask = [.height]
        sidebarRule.boxType = .custom
        sidebarRule.borderWidth = 0
        sidebarRule.fillColor = borderCol
        sidebar.addSubview(sidebarRule)

        let moduleLabel = NSTextField(labelWithString: "INVESTMENT RESEARCH · 投资研究")
        moduleLabel.frame = NSRect(x: 20, y: 774, width: 206, height: 18)
        moduleLabel.autoresizingMask = [.minYMargin]
        moduleLabel.font = NSFont.systemFont(ofSize: 10.5, weight: .semibold)
        moduleLabel.textColor = warmAccent
        sidebar.addSubview(moduleLabel)

        let title = NSTextField(labelWithString: "指数估值")
        title.frame = NSRect(x: 18, y: 738, width: 205, height: 32)
        title.autoresizingMask = [.minYMargin]
        title.font = NSFont.systemFont(ofSize: 24, weight: .bold)
        sidebar.addSubview(title)

        let subtitle = NSTextField(wrappingLabelWithString: "估值分位、趋势、创新高等待与 6 个月收益预估")
        subtitle.frame = NSRect(x: 20, y: 692, width: 204, height: 42)
        subtitle.autoresizingMask = [.minYMargin]
        subtitle.font = NSFont.systemFont(ofSize: 12)
        subtitle.textColor = NSColor.secondaryLabelColor
        sidebar.addSubview(subtitle)

        let scheduleBox = NSBox(frame: NSRect(x: 16, y: 606, width: 212, height: 72))
        scheduleBox.autoresizingMask = [.minYMargin]
        scheduleBox.boxType = .custom
        scheduleBox.cornerRadius = 11
        scheduleBox.borderWidth = 1
        scheduleBox.borderColor = borderCol
        scheduleBox.fillColor = cardBg
        sidebar.addSubview(scheduleBox)

        let scheduleTitle = NSTextField(labelWithString: "自动更新与邮件")
        scheduleTitle.frame = NSRect(x: 30, y: 644, width: 180, height: 18)
        scheduleTitle.autoresizingMask = [.minYMargin]
        scheduleTitle.font = NSFont.systemFont(ofSize: 12, weight: .semibold)
        scheduleTitle.textColor = warmAccent
        sidebar.addSubview(scheduleTitle)

        let scheduleDetail = NSTextField(labelWithString: "08/10/12点补齐后发一次\n20:00 中美全市场更新")
        scheduleDetail.frame = NSRect(x: 30, y: 615, width: 184, height: 30)
        scheduleDetail.autoresizingMask = [.minYMargin]
        scheduleDetail.font = NSFont.systemFont(ofSize: 11)
        scheduleDetail.textColor = NSColor.secondaryLabelColor
        scheduleDetail.maximumNumberOfLines = 2
        sidebar.addSubview(scheduleDetail)

        let updateButton = NSButton(title: "更新全部数据", target: self, action: #selector(updateValuationData))
        updateButton.frame = NSRect(x: 18, y: 550, width: 208, height: 36)
        updateButton.autoresizingMask = [.minYMargin]
        updateButton.bezelStyle = .rounded
        updateButton.contentTintColor = warmAccent
        sidebar.addSubview(updateButton)

        let refreshButton = NSButton(title: "刷新当前视图", target: self, action: #selector(refreshValuationDashboard))
        refreshButton.frame = NSRect(x: 18, y: 506, width: 208, height: 34)
        refreshButton.autoresizingMask = [.minYMargin]
        refreshButton.bezelStyle = .rounded
        sidebar.addSubview(refreshButton)

        let sendButton = NSButton(title: "发送详版邮件", target: self, action: #selector(sendValuationEmail))
        sendButton.frame = NSRect(x: 18, y: 462, width: 118, height: 34)
        sendButton.autoresizingMask = [.minYMargin]
        sendButton.bezelStyle = .rounded
        sendButton.contentTintColor = warmAccent
        sidebar.addSubview(sendButton)

        let emailSettings = NSButton(title: "邮件设置", target: self, action: #selector(openIndexEmailSettings))
        emailSettings.frame = NSRect(x: 140, y: 462, width: 86, height: 34)
        emailSettings.autoresizingMask = [.minYMargin]
        emailSettings.bezelStyle = .rounded
        sidebar.addSubview(emailSettings)

        let folderButton = NSButton(title: "打开报告目录", target: self, action: #selector(openValuationReportFolder))
        folderButton.frame = NSRect(x: 18, y: 418, width: 208, height: 34)
        folderButton.autoresizingMask = [.minYMargin]
        folderButton.bezelStyle = .rounded
        sidebar.addSubview(folderButton)

        let backButton = NSButton(title: "返回内容监控", target: self, action: #selector(showWindow))
        backButton.frame = NSRect(x: 18, y: 374, width: 208, height: 34)
        backButton.autoresizingMask = [.minYMargin]
        backButton.bezelStyle = .rounded
        sidebar.addSubview(backButton)

        let fundsButton = NSButton(title: "基金渠道 / 费率 / 额度", target: self, action: #selector(openFundPurchaseQuery))
        fundsButton.frame = NSRect(x: 18, y: 330, width: 208, height: 34)
        fundsButton.autoresizingMask = [.minYMargin]
        fundsButton.bezelStyle = .rounded
        sidebar.addSubview(fundsButton)

        valuationStatusLabel.frame = NSRect(x: 20, y: 24, width: 202, height: 64)
        valuationStatusLabel.autoresizingMask = [.maxYMargin]
        valuationStatusLabel.alignment = .left
        valuationStatusLabel.font = NSFont.systemFont(ofSize: 12)
        valuationStatusLabel.textColor = NSColor.secondaryLabelColor
        valuationStatusLabel.maximumNumberOfLines = 3
        valuationStatusLabel.lineBreakMode = .byWordWrapping
        sidebar.addSubview(valuationStatusLabel)

        valuationWebView.frame = NSRect(x: sidebarWidth, y: 0, width: width - sidebarWidth, height: height)
        valuationWebView.autoresizingMask = [.width, .height]
        valuationWebView.setValue(false, forKey: "drawsBackground")
        valuationWebView.navigationDelegate = self
        content.addSubview(valuationWebView)

        valuationWindow = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: width, height: height),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        valuationWindow?.title = "信息监控决策台 · 指数估值"
        valuationWindow?.appearance = NSAppearance(named: .darkAqua)
        valuationWindow?.minSize = NSSize(width: 1000, height: 620)
        valuationWindow?.isReleasedWhenClosed = false
        valuationWindow?.contentView = content
        valuationWindow?.center()
    }

    private func layoutMainWindow() {
        guard let content = window?.contentView else {
            return
        }
        let width = content.bounds.width
        let toolbarHeight: CGFloat = 92
        bottomToolbar.frame = NSRect(x: 0, y: 0, width: width, height: toolbarHeight)

        let previewBottom = toolbarHeight + 12
        // The preview must end below the account selector. Using the selector's
        // real frame keeps the regions separated after every window resize.
        let controlsBoundary = accountPopup.frame.minY - 14
        let previewTop = max(previewBottom + 140, controlsBoundary)
        previewBox.frame = NSRect(
            x: 24,
            y: previewBottom,
            width: max(320, width - 48),
            height: max(120, previewTop - previewBottom)
        )
        markdownWebView.frame = previewBox.bounds.insetBy(dx: 1, dy: 1)
        markdownTextScrollView.frame = previewBox.bounds.insetBy(dx: 1, dy: 1)
        markdownTextView.textContainer?.containerSize = NSSize(width: markdownTextScrollView.contentSize.width, height: CGFloat.greatestFiniteMagnitude)
    }

    func windowDidResize(_ notification: Notification) {
        layoutMainWindow()
    }

    private func buildAccountWindow() {
        let content = NSView(frame: NSRect(x: 0, y: 0, width: 520, height: 420))

        let title = NSTextField(labelWithString: "账号管理")
        title.frame = NSRect(x: 24, y: 370, width: 220, height: 30)
        title.autoresizingMask = [.minYMargin]
        title.font = NSFont.boldSystemFont(ofSize: 22)
        content.addSubview(title)

        let hint = NSTextField(labelWithString: "选择平台后输入用户 ID 和昵称，保存后点“立即运行一次”即可生成独立 Markdown。")
        hint.frame = NSRect(x: 26, y: 346, width: 460, height: 20)
        hint.autoresizingMask = [.width, .minYMargin]
        hint.textColor = NSColor.secondaryLabelColor
        hint.font = NSFont.systemFont(ofSize: 12)
        content.addSubview(hint)

        let platformLabel = NSTextField(labelWithString: "平台")
        platformLabel.frame = NSRect(x: 28, y: 302, width: 46, height: 22)
        platformLabel.autoresizingMask = [.minYMargin]
        content.addSubview(platformLabel)
        accountPlatformPopup.frame = NSRect(x: 76, y: 298, width: 86, height: 28)
        accountPlatformPopup.autoresizingMask = [.minYMargin]
        accountPlatformPopup.addItems(withTitles: ["微博", "雪球"])
        content.addSubview(accountPlatformPopup)

        let uidLabel = NSTextField(labelWithString: "用户 ID")
        uidLabel.frame = NSRect(x: 174, y: 302, width: 60, height: 22)
        uidLabel.autoresizingMask = [.minYMargin]
        content.addSubview(uidLabel)
        accountUidField.frame = NSRect(x: 234, y: 298, width: 120, height: 28)
        accountUidField.autoresizingMask = [.minYMargin]
        accountUidField.placeholderString = "微博 UID / 雪球 user_id"
        content.addSubview(accountUidField)

        let nameLabel = NSTextField(labelWithString: "昵称")
        nameLabel.frame = NSRect(x: 366, y: 302, width: 40, height: 22)
        nameLabel.autoresizingMask = [.minYMargin]
        content.addSubview(nameLabel)
        accountNameField.frame = NSRect(x: 406, y: 298, width: 78, height: 28)
        accountNameField.autoresizingMask = [.width, .minYMargin]
        accountNameField.placeholderString = "本地显示名"
        content.addSubview(accountNameField)

        accountEnabledButton.frame = NSRect(x: 108, y: 260, width: 120, height: 24)
        accountEnabledButton.autoresizingMask = [.minYMargin]
        accountEnabledButton.state = .on
        content.addSubview(accountEnabledButton)

        let addButton = NSButton(title: "添加 / 更新账号", target: self, action: #selector(addOrUpdateAccount))
        addButton.frame = NSRect(x: 250, y: 256, width: 130, height: 32)
        addButton.autoresizingMask = [.minXMargin, .minYMargin]
        content.addSubview(addButton)

        let rawButton = NSButton(title: "打开配置文件", target: self, action: #selector(openRawAccountConfig))
        rawButton.frame = NSRect(x: 392, y: 256, width: 104, height: 32)
        rawButton.autoresizingMask = [.minXMargin, .minYMargin]
        content.addSubview(rawButton)

        let cookieButton = NSButton(title: "Cookie", target: self, action: #selector(openCookieConfig))
        cookieButton.frame = NSRect(x: 392, y: 216, width: 104, height: 32)
        cookieButton.autoresizingMask = [.minXMargin, .minYMargin]
        content.addSubview(cookieButton)

        let scroll = NSScrollView(frame: NSRect(x: 24, y: 24, width: 472, height: 214))
        scroll.autoresizingMask = [.width, .height]
        scroll.hasVerticalScroller = true
        scroll.borderType = .bezelBorder
        accountListView.isEditable = false
        accountListView.font = NSFont.monospacedSystemFont(ofSize: 12, weight: .regular)
        accountListView.textContainerInset = NSSize(width: 8, height: 8)
        scroll.documentView = accountListView
        content.addSubview(scroll)

        accountWindow = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 520, height: 420),
            styleMask: [.titled, .closable, .resizable],
            backing: .buffered,
            defer: false
        )
        accountWindow?.title = "账号管理"
        accountWindow?.minSize = NSSize(width: 520, height: 420)
        accountWindow?.isReleasedWhenClosed = false
        accountWindow?.contentView = content
        accountWindow?.center()
        refreshAccountList()
    }

    private func buildCookieWindow() {
        let content = NSView(frame: NSRect(x: 0, y: 0, width: 640, height: 380))

        let title = NSTextField(labelWithString: "平台 Cookie")
        title.frame = NSRect(x: 24, y: 326, width: 220, height: 30)
        title.font = NSFont.boldSystemFont(ofSize: 22)
        content.addSubview(title)

        let hint = NSTextField(labelWithString: "仅使用你手动提供的 Cookie，请勿分享或提交到仓库。")
        hint.frame = NSRect(x: 26, y: 300, width: 590, height: 20)
        hint.textColor = NSColor.secondaryLabelColor
        hint.font = NSFont.systemFont(ofSize: 12)
        content.addSubview(hint)

        let example = NSTextField(labelWithString: "微博示例：SUB=...; SUBP=...；雪球示例：xq_a_token=...; xqat=...。")
        example.frame = NSRect(x: 28, y: 280, width: 584, height: 18)
        example.textColor = NSColor.tertiaryLabelColor
        example.font = NSFont.systemFont(ofSize: 11)
        content.addSubview(example)

        let weiboLabel = NSTextField(labelWithString: "微博 Cookie")
        weiboLabel.frame = NSRect(x: 28, y: 252, width: 160, height: 20)
        content.addSubview(weiboLabel)

        let cookieScroll = NSScrollView(frame: NSRect(x: 28, y: 172, width: 584, height: 74))
        cookieScroll.borderType = .bezelBorder
        cookieScroll.hasVerticalScroller = true
        cookieScroll.autohidesScrollers = true
        cookieScroll.drawsBackground = true

        weiboCookieTextView.frame = cookieScroll.bounds
        weiboCookieTextView.minSize = NSSize(width: 0, height: cookieScroll.contentSize.height)
        weiboCookieTextView.maxSize = NSSize(width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude)
        weiboCookieTextView.isVerticallyResizable = true
        weiboCookieTextView.isHorizontallyResizable = false
        weiboCookieTextView.autoresizingMask = [.width]
        weiboCookieTextView.textContainer?.containerSize = NSSize(width: cookieScroll.contentSize.width, height: CGFloat.greatestFiniteMagnitude)
        weiboCookieTextView.textContainer?.widthTracksTextView = true
        weiboCookieTextView.font = NSFont.monospacedSystemFont(ofSize: 12, weight: .regular)
        weiboCookieTextView.isRichText = false
        weiboCookieTextView.allowsUndo = true
        weiboCookieTextView.textContainerInset = NSSize(width: 8, height: 8)
        cookieScroll.documentView = weiboCookieTextView
        content.addSubview(cookieScroll)

        let xueqiuLabel = NSTextField(labelWithString: "雪球 Cookie")
        xueqiuLabel.frame = NSRect(x: 28, y: 142, width: 160, height: 20)
        content.addSubview(xueqiuLabel)

        let xueqiuCookieScroll = NSScrollView(frame: NSRect(x: 28, y: 62, width: 584, height: 74))
        xueqiuCookieScroll.borderType = .bezelBorder
        xueqiuCookieScroll.hasVerticalScroller = true
        xueqiuCookieScroll.autohidesScrollers = true
        xueqiuCookieScroll.drawsBackground = true

        xueqiuCookieTextView.frame = xueqiuCookieScroll.bounds
        xueqiuCookieTextView.minSize = NSSize(width: 0, height: xueqiuCookieScroll.contentSize.height)
        xueqiuCookieTextView.maxSize = NSSize(width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude)
        xueqiuCookieTextView.isVerticallyResizable = true
        xueqiuCookieTextView.isHorizontallyResizable = false
        xueqiuCookieTextView.autoresizingMask = [.width]
        xueqiuCookieTextView.textContainer?.containerSize = NSSize(width: xueqiuCookieScroll.contentSize.width, height: CGFloat.greatestFiniteMagnitude)
        xueqiuCookieTextView.textContainer?.widthTracksTextView = true
        xueqiuCookieTextView.font = NSFont.monospacedSystemFont(ofSize: 12, weight: .regular)
        xueqiuCookieTextView.isRichText = false
        xueqiuCookieTextView.allowsUndo = true
        xueqiuCookieTextView.textContainerInset = NSSize(width: 8, height: 8)
        xueqiuCookieScroll.documentView = xueqiuCookieTextView
        content.addSubview(xueqiuCookieScroll)

        let pasteButton = NSButton(title: "粘贴", target: self, action: #selector(pasteWeiboCookie))
        pasteButton.frame = NSRect(x: 280, y: 18, width: 90, height: 32)
        content.addSubview(pasteButton)

        let saveButton = NSButton(title: "保存 Cookie", target: self, action: #selector(saveWeiboCookieSettings))
        saveButton.frame = NSRect(x: 392, y: 18, width: 110, height: 32)
        content.addSubview(saveButton)

        let clearButton = NSButton(title: "清空", target: self, action: #selector(clearWeiboCookie))
        clearButton.frame = NSRect(x: 522, y: 18, width: 90, height: 32)
        content.addSubview(clearButton)

        cookieWindow = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 640, height: 380),
            styleMask: [.titled, .closable],
            backing: .buffered,
            defer: false
        )
        cookieWindow?.title = "平台 Cookie"
        cookieWindow?.isReleasedWhenClosed = false
        cookieWindow?.contentView = content
        cookieWindow?.center()
    }

    private func refreshAccountList() {
        accountFileQueue.async {
            let accounts = loadAccountsConfig()
            let text = accounts.map {
                let platform = $0.platform == "xueqiu" ? "雪球" : "微博"
                return "\($0.enabled ? "ON " : "OFF") [\(platform)] \($0.screenName)  id=\($0.uid)  cookie_env=\($0.cookieEnv)"
            }.joined(separator: "\n")
            DispatchQueue.main.async { [weak self] in
                self?.accountListView.string = text.isEmpty ? "暂无可读取的账号。" : text
            }
        }
    }

    private func buildFeishuWindow() {
        let content = NSView(frame: NSRect(x: 0, y: 0, width: 620, height: 300))

        let title = NSTextField(labelWithString: "飞书官方应用机器人")
        title.frame = NSRect(x: 24, y: 248, width: 300, height: 30)
        title.font = NSFont.boldSystemFont(ofSize: 22)
        content.addSubview(title)

        let hint = NSTextField(labelWithString: "用于微博 / 雪球动态推送。指数推荐通过邮件发送。")
        hint.frame = NSRect(x: 26, y: 222, width: 568, height: 20)
        hint.textColor = NSColor.secondaryLabelColor
        hint.font = NSFont.systemFont(ofSize: 12)
        content.addSubview(hint)

        let appIDLabel = NSTextField(labelWithString: "App ID")
        appIDLabel.frame = NSRect(x: 28, y: 176, width: 100, height: 22)
        content.addSubview(appIDLabel)
        feishuAppIDField.frame = NSRect(x: 140, y: 172, width: 450, height: 28)
        feishuAppIDField.placeholderString = "cli_xxxxxxxxxxxxxxxx"
        content.addSubview(feishuAppIDField)

        let appSecretLabel = NSTextField(labelWithString: "App Secret")
        appSecretLabel.frame = NSRect(x: 28, y: 132, width: 100, height: 22)
        content.addSubview(appSecretLabel)
        feishuAppSecretField.frame = NSRect(x: 140, y: 128, width: 450, height: 28)
        feishuAppSecretField.placeholderString = "仅保存在本机配置文件中"
        content.addSubview(feishuAppSecretField)

        let receiverLabel = NSTextField(labelWithString: "接收邮箱")
        receiverLabel.frame = NSRect(x: 28, y: 88, width: 100, height: 22)
        content.addSubview(receiverLabel)
        feishuReceiverEmailField.frame = NSRect(x: 140, y: 84, width: 450, height: 28)
        feishuReceiverEmailField.placeholderString = "你的飞书登录邮箱"
        content.addSubview(feishuReceiverEmailField)

        feishuAutoSendButton.frame = NSRect(x: 140, y: 48, width: 320, height: 24)
        content.addSubview(feishuAutoSendButton)

        let saveButton = NSButton(title: "保存配置", target: self, action: #selector(saveFeishuSettings))
        saveButton.frame = NSRect(x: 344, y: 10, width: 110, height: 32)
        content.addSubview(saveButton)

        let sendButton = NSButton(title: "发送最新动态", target: self, action: #selector(sendSelectedMarkdownToFeishu))
        sendButton.frame = NSRect(x: 466, y: 10, width: 124, height: 32)
        content.addSubview(sendButton)

        feishuWindow = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 620, height: 300),
            styleMask: [.titled, .closable],
            backing: .buffered,
            defer: false
        )
        feishuWindow?.title = "微博 / 雪球 · 飞书设置"
        feishuWindow?.isReleasedWhenClosed = false
        feishuWindow?.contentView = content
        feishuWindow?.center()
    }

    private func refreshFeishuConfigWindow() {
        let config = loadFeishuConfig()
        feishuAppIDField.stringValue = config.appID
        feishuAppSecretField.stringValue = config.appSecret
        feishuReceiverEmailField.stringValue = config.receiverID
        feishuAutoSendButton.state = config.autoSendEnabled ? .on : .off
    }

    private func buildDeepSeekWindow() {
        let content = NSView(frame: NSRect(x: 0, y: 0, width: 620, height: 310))

        let title = NSTextField(labelWithString: "DeepSeek 配置")
        title.frame = NSRect(x: 24, y: 258, width: 260, height: 30)
        title.font = NSFont.boldSystemFont(ofSize: 22)
        content.addSubview(title)

        let hint = NSTextField(wrappingLabelWithString: "微博、雪球与指数估值共用此配置。默认使用 DeepSeek V4.1 Flash；失败时回退本地规则。")
        hint.frame = NSRect(x: 26, y: 226, width: 568, height: 30)
        hint.textColor = NSColor.secondaryLabelColor
        hint.font = NSFont.systemFont(ofSize: 12)
        content.addSubview(hint)

        deepseekEnabledButton.frame = NSRect(x: 118, y: 198, width: 180, height: 24)
        content.addSubview(deepseekEnabledButton)

        let keyLabel = NSTextField(labelWithString: "API Key")
        keyLabel.frame = NSRect(x: 28, y: 160, width: 80, height: 22)
        content.addSubview(keyLabel)

        deepseekApiKeyField.frame = NSRect(x: 118, y: 156, width: 450, height: 28)
        deepseekApiKeyField.placeholderString = "sk-..."
        deepseekApiKeyField.isEditable = true
        deepseekApiKeyField.isSelectable = true
        content.addSubview(deepseekApiKeyField)

        let baseLabel = NSTextField(labelWithString: "Base URL")
        baseLabel.frame = NSRect(x: 28, y: 120, width: 80, height: 22)
        content.addSubview(baseLabel)

        deepseekBaseURLField.frame = NSRect(x: 118, y: 116, width: 450, height: 28)
        deepseekBaseURLField.placeholderString = "https://api.deepseek.com"
        deepseekBaseURLField.isEditable = true
        deepseekBaseURLField.isSelectable = true
        content.addSubview(deepseekBaseURLField)

        let modelLabel = NSTextField(labelWithString: "模型")
        modelLabel.frame = NSRect(x: 28, y: 80, width: 80, height: 22)
        content.addSubview(modelLabel)

        deepseekModelField.frame = NSRect(x: 118, y: 76, width: 220, height: 28)
        deepseekModelField.placeholderString = "deepseek-flash"
        deepseekModelField.toolTip = "DeepSeek V4.1 Flash 官方模型名：deepseek-flash"
        deepseekModelField.isEditable = true
        deepseekModelField.isSelectable = true
        content.addSubview(deepseekModelField)

        let pasteButton = NSButton(title: "粘贴 Key", target: self, action: #selector(pasteDeepSeekApiKey))
        pasteButton.frame = NSRect(x: 240, y: 26, width: 100, height: 32)
        content.addSubview(pasteButton)

        let saveButton = NSButton(title: "保存配置", target: self, action: #selector(saveDeepSeekSettings))
        saveButton.frame = NSRect(x: 358, y: 26, width: 110, height: 32)
        content.addSubview(saveButton)

        let disableButton = NSButton(title: "关闭", target: self, action: #selector(disableDeepSeekSettings))
        disableButton.frame = NSRect(x: 488, y: 26, width: 80, height: 32)
        content.addSubview(disableButton)

        deepseekWindow = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 620, height: 310),
            styleMask: [.titled, .closable],
            backing: .buffered,
            defer: false
        )
        deepseekWindow?.title = "DeepSeek 配置"
        deepseekWindow?.isReleasedWhenClosed = false
        deepseekWindow?.contentView = content
        deepseekWindow?.center()
    }

    private func refreshDeepSeekConfigWindow() {
        let config = loadDeepSeekConfig()
        deepseekEnabledButton.state = config.enabled ? .on : .off
        deepseekApiKeyField.stringValue = config.apiKey
        deepseekBaseURLField.stringValue = config.baseURL
        deepseekModelField.stringValue = config.model
    }

    private func jsonString(_ object: Any) -> String {
        guard JSONSerialization.isValidJSONObject(object),
              let data = try? JSONSerialization.data(withJSONObject: object, options: [.prettyPrinted, .sortedKeys]) else {
            return "{}"
        }
        return String(data: data, encoding: .utf8) ?? "{}"
    }

    private func clipped(_ value: String, limit: Int) -> String {
        if value.count <= limit {
            return value
        }
        return String(value.prefix(limit)) + "..."
    }

    private func feishuLatestPostPayloadObject(doc: AccountDocument) -> [String: Any] {
        let platformName = doc.platform == "xueqiu" ? "雪球" : "微博"
        let homepage = doc.platform == "xueqiu" ? "https://xueqiu.com/u/\(doc.uid)" : "https://weibo.com/u/\(doc.uid)"
        var latestSummary: [String: Any] = [
            "platform": doc.platform,
            "uid": doc.uid,
            "screen_name": doc.screenName,
            "generated_at": ISO8601DateFormatter().string(from: Date()),
            "latest_post": [
                "created_at": doc.latestPostAt,
                "url": "",
                "text": ""
            ],
            "ai_summary": [
                "summary": "暂未找到最新微博摘要文件。",
                "targets": [[
                    "target": "暂无明确股票或行业标的",
                    "type": "-",
                    "stance": "中性/无明确判断",
                    "reason": "当前账号还没有生成 latest_post_summary.json，请先点击“立即运行一次”。"
                ]]
            ]
        ]
        if !doc.latestPostPath.isEmpty,
           let data = try? Data(contentsOf: URL(fileURLWithPath: doc.latestPostPath)),
           let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            latestSummary = object
        }
        return [
            "event_type": "\(doc.platform)_archive_latest_post_analysis",
            "schema_version": "1.0",
            "generated_at": ISO8601DateFormatter().string(from: Date()),
            "account": [
                "platform": doc.platform,
                "platform_name": platformName,
                "uid": doc.uid,
                "screen_name": doc.screenName,
                "homepage": homepage
            ],
            "archive": [
                "posts_count": Int(doc.posts) ?? 0,
                "latest_post_at": doc.latestPostAt,
                "markdown_path": doc.markdownPath,
                "latest_post_file": doc.latestPostPath
            ],
            "latest": latestSummary,
            "variables": [
                "account_uid": doc.uid,
                "account_screen_name": doc.screenName,
                "latest_post_at": doc.latestPostAt,
                "posts_count": Int(doc.posts) ?? 0,
                "markdown_path": doc.markdownPath,
                "latest_post_file": doc.latestPostPath
            ]
        ]
    }

    private func feishuNotificationPayload(doc: AccountDocument) -> [String: Any] {
        let platformName = doc.platform == "xueqiu" ? "雪球" : "微博"
        let payload = feishuLatestPostPayloadObject(doc: doc)
        let latest = payload["latest"] as? [String: Any] ?? [:]
        let post = latest["latest_post"] as? [String: Any] ?? [:]
        let summary = latest["ai_summary"] as? [String: Any] ?? [:]
        let targets = summary["targets"] as? [[String: Any]] ?? []

        let postText = clipped(post["text"] as? String ?? "暂无正文", limit: 1500)
        let postURL = post["url"] as? String ?? ""
        let source = post["source"] as? String ?? "-"
        let createdAt = post["created_at"] as? String ?? doc.latestPostAt
        let metrics = "\(post["reposts_count"] ?? 0)/\(post["comments_count"] ?? 0)/\(post["attitudes_count"] ?? 0)"
        let targetLines = targets.map { target in
            let name = target["target"] as? String ?? "未知标的"
            let stance = target["stance"] as? String ?? "未知态度"
            let reason = target["reason"] as? String ?? "-"
            return "- \(name)｜\(stance)：\(reason)"
        }.joined(separator: "\n")
        let title = "\(platformName)最新分析：\(doc.screenName)"
        let content = [
            "账号：\(doc.screenName)（\(doc.uid)）",
            "平台：\(platformName)",
            "时间：\(createdAt)",
            "来源：\(source)",
            "转评赞：\(metrics)",
            "",
            "最新\(platformName)动态：",
            postText,
            "",
            "AI 标的判断：",
            targetLines.isEmpty ? "- 暂无明确股票或行业标的。" : targetLines,
            "",
            postURL.isEmpty ? "" : "原文：\(postURL)"
        ].filter { !$0.isEmpty }.joined(separator: "\n")

        return [
            "title": title,
            "content": content,
            "account_name": doc.screenName,
            "account_uid": doc.uid,
            "platform": doc.platform,
            "platform_name": platformName,
            "latest_post_time": createdAt,
            "latest_post_url": postURL,
            "latest_post_text": postText,
            "source": source,
            "metrics": metrics,
            "targets_text": targetLines.isEmpty ? "- 暂无明确股票或行业标的。" : targetLines,
            "targets": targets,
            "raw_json": payload
        ]
    }

    private func showAlert(title: String, message: String) {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = message
        alert.alertStyle = .informational
        alert.addButton(withTitle: "好")
        alert.runModal()
    }

    private func confirmFeishuSend(doc: AccountDocument, destination: String) -> Bool {
        let platformName = doc.platform == "xueqiu" ? "雪球" : "微博"
        let alert = NSAlert()
        alert.messageText = "确认发送账号动态到飞书？"
        alert.informativeText = "将把当前选中账号的最新一条\(platformName)动态，以及这条内容里的标的看好/看衰判断，发送给飞书官方应用机器人：\n\(destination)\n\n账号：\(doc.screenName)（\(doc.uid)）\n最新时间：\(doc.latestPostAt)\n摘要文件：\(doc.latestPostPath)"
        alert.alertStyle = .warning
        alert.addButton(withTitle: "发送")
        alert.addButton(withTitle: "取消")
        return alert.runModal() == .alertFirstButtonReturn
    }

    private func postToOfficialFeishu(config: FeishuConfig, payload: [String: Any], valuationContext: Bool = false) {
        guard !isManualFeishuSending else {
            actionMessage = "上一条手动飞书发送仍在进行中，请稍候。"
            actionLabel.stringValue = actionMessage
            return
        }
        guard let tokenURL = URL(string: "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"),
              let tokenData = try? JSONSerialization.data(withJSONObject: ["app_id": config.appID, "app_secret": config.appSecret]) else {
            actionMessage = "飞书官方机器人配置无效。"
            rebuildMenu()
            return
        }
        isManualFeishuSending = true
        var tokenRequest = URLRequest(url: tokenURL)
        tokenRequest.httpMethod = "POST"
        tokenRequest.timeoutInterval = 12
        tokenRequest.setValue("application/json; charset=utf-8", forHTTPHeaderField: "Content-Type")
        tokenRequest.httpBody = tokenData
        actionMessage = "正在通过飞书官方机器人发送..."
        actionLabel.stringValue = actionMessage
        if valuationContext {
            valuationStatusLabel.stringValue = "正在发送今日Top 5…"
        }
        URLSession.shared.dataTask(with: tokenRequest) { [weak self] data, _, error in
            guard let self else { return }
            guard error == nil,
                  let data,
                  let tokenObject = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let token = tokenObject["tenant_access_token"] as? String, !token.isEmpty else {
                DispatchQueue.main.async {
                    self.isManualFeishuSending = false
                    self.actionMessage = "获取飞书应用凭证失败，请检查 App ID 和 App Secret。"
                    if valuationContext { self.valuationStatusLabel.stringValue = self.actionMessage }
                    self.rebuildMenu()
                }
                return
            }
            let title = payload["title"] as? String ?? "市场监控通知"
            let content = payload["content"] as? String ?? ""
            guard let encodedText = try? JSONSerialization.data(
                withJSONObject: ["text": "\(title)\n\n\(content)"]
            ), let encodedTextString = String(data: encodedText, encoding: .utf8) else {
                DispatchQueue.main.async {
                    self.isManualFeishuSending = false
                    self.actionMessage = "飞书消息正文编码失败。"
                    self.rebuildMenu()
                }
                return
            }
            let messageObject: [String: Any] = [
                "receive_id": config.receiverID,
                "msg_type": "text",
                "content": encodedTextString
            ]
            var components = URLComponents(string: "https://open.feishu.cn/open-apis/im/v1/messages")
            components?.queryItems = [URLQueryItem(name: "receive_id_type", value: config.receiverIDType)]
            guard let body = try? JSONSerialization.data(withJSONObject: messageObject),
                  let url = components?.url else {
                DispatchQueue.main.async {
                    self.isManualFeishuSending = false
                    self.actionMessage = "飞书消息生成失败。"
                    self.rebuildMenu()
                }
                return
            }
            var messageRequest = URLRequest(url: url)
            messageRequest.httpMethod = "POST"
            messageRequest.timeoutInterval = 12
            messageRequest.setValue("application/json; charset=utf-8", forHTTPHeaderField: "Content-Type")
            messageRequest.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
            messageRequest.httpBody = body
            URLSession.shared.dataTask(with: messageRequest) { data, response, error in
                let success = error == nil && (response as? HTTPURLResponse).map { (200...299).contains($0.statusCode) } == true
                let apiCode = (data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }?["code"] as? NSNumber)?.intValue
                DispatchQueue.main.async {
                    self.isManualFeishuSending = false
                    if success && apiCode == 0 {
                        self.actionMessage = "已通过飞书官方机器人发送。"
                    } else if error != nil {
                        self.actionMessage = "飞书发送结果未知：请求可能已送达，请先核对飞书再重试。"
                    } else {
                        self.actionMessage = "飞书官方机器人发送失败，请检查权限、可用范围和接收人。"
                    }
                    if valuationContext { self.valuationStatusLabel.stringValue = self.actionMessage }
                    self.rebuildMenu()
                }
            }.resume()
        }.resume()
    }

    private func selectInterval(_ minutes: Int) {
        isUpdatingIntervalPopup = true
        let oldTarget = intervalPopup.target
        let oldAction = intervalPopup.action
        intervalPopup.target = nil
        intervalPopup.action = nil
        defer {
            intervalPopup.target = oldTarget
            intervalPopup.action = oldAction
            isUpdatingIntervalPopup = false
        }
        let title: String
        switch minutes {
        case 5: title = "5分钟"
        case 10: title = "10分钟"
        case 20: title = "20分钟"
        case 30: title = "30分钟"
        default: title = "1小时"
        }
        intervalPopup.selectItem(withTitle: title)
    }

    private func selectedDocument() -> AccountDocument? {
        let docs = cachedAccountDocs
        let key = selectedAccountUID ?? (accountPopup.selectedItem?.representedObject as? String)
        if let key, let selected = docs.first(where: { "\($0.platform):\($0.uid)" == key || $0.uid == key }) {
            return selected
        }
        return docs.first
    }

    private func refreshAccountPopup() {
        let docs = cachedAccountDocs
        isUpdatingAccountPopup = true
        let oldTarget = accountPopup.target
        let oldAction = accountPopup.action
        accountPopup.target = nil
        accountPopup.action = nil
        defer {
            accountPopup.target = oldTarget
            accountPopup.action = oldAction
            isUpdatingAccountPopup = false
        }

        let previousUID = selectedAccountUID ?? (accountPopup.selectedItem?.representedObject as? String)
        accountPopup.removeAllItems()
        guard !docs.isEmpty else {
            accountPopup.addItem(withTitle: "暂无账号")
            accountPopup.isEnabled = false
            selectedAccountUID = nil
            return
        }

        accountPopup.isEnabled = true
        for doc in docs {
            let mark = !doc.fetchOK ? "×" : (doc.deliveryOK == false ? "!" : "✓")
            let platform = doc.platform == "xueqiu" ? "雪球" : "微博"
            accountPopup.addItem(withTitle: "\(mark) [\(platform)] \(doc.screenName)（\(doc.uid)）")
            accountPopup.lastItem?.representedObject = "\(doc.platform):\(doc.uid)"
        }

        if let previousUID, let index = docs.firstIndex(where: { "\($0.platform):\($0.uid)" == previousUID || $0.uid == previousUID }) {
            accountPopup.selectItem(at: index)
            selectedAccountUID = previousUID
        } else {
            accountPopup.selectItem(at: 0)
            selectedAccountUID = docs.first.map { "\($0.platform):\($0.uid)" }
        }
    }

    private func markdownRenderKey(for doc: AccountDocument) -> String {
        let path = doc.markdownPath
        let modified = (try? FileManager.default.attributesOfItem(atPath: path)[.modificationDate] as? Date) ?? Date(timeIntervalSince1970: 0)
        return "\(doc.uid)|\(path)|\(modified.timeIntervalSince1970)"
    }

    private func setMarkdownPreview(_ markdown: String, baseURL: URL? = nil) {
        markdownTextView.textStorage?.setAttributedString(renderMarkdownAttributedString(markdown, baseURL: baseURL))
        markdownTextView.scrollToBeginningOfDocument(nil)
    }

    private func showMarkdownFallback() {
        markdownWebView.isHidden = true
        markdownTextScrollView.isHidden = false
    }

    private func showRenderedMarkdown() {
        markdownTextScrollView.isHidden = true
        markdownWebView.isHidden = false
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        if webView === discoveryWebView {
            let args = ProcessInfo.processInfo.arguments
            if let index = args.firstIndex(of: "--audit-author-discovery"), args.indices.contains(index + 1) {
                auditAuthorDiscovery(at: args[index + 1], sizes: [NSSize(width: 1000, height: 740), NSSize(width: 700, height: 480)], results: [])
            }
            return
        }
        if webView === valuationWebView {
            let args = ProcessInfo.processInfo.arguments
            if let index = args.firstIndex(of: "--audit-index-dashboard"), args.indices.contains(index + 1) {
                auditValuationDashboard(at: args[index + 1], sizes: [NSSize(width: 1160, height: 820), NSSize(width: 1000, height: 620)], results: [])
            }
            return
        }
        if webView === emailPreviewWebView {
            let args = ProcessInfo.processInfo.arguments
            if let index = args.firstIndex(of: "--preview-layout-audit"), args.indices.contains(index + 1) {
                auditEmailPreview(at: args[index + 1], sizes: [NSSize(width: 840, height: 700), NSSize(width: 560, height: 440)], results: [])
            }
            return
        }
        showRenderedMarkdown()
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        debugLog("markdown webview render failed: \(error.localizedDescription)")
        showMarkdownFallback()
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        debugLog("markdown webview provisional render failed: \(error.localizedDescription)")
        showMarkdownFallback()
    }

    private func renderMarkdownAttributedString(_ markdown: String, baseURL: URL? = nil) -> NSAttributedString {
        let textColor = NSColor(calibratedWhite: 0.92, alpha: 1.0)
        let paragraph = NSMutableParagraphStyle()
        paragraph.lineSpacing = 3
        paragraph.paragraphSpacing = 8

        if #available(macOS 12.0, *) {
            do {
                let rendered = try NSMutableAttributedString(
                    markdown: markdown,
                    options: AttributedString.MarkdownParsingOptions(
                        interpretedSyntax: .full
                    ),
                    baseURL: baseURL
                )
                let fullRange = NSRange(location: 0, length: rendered.length)
                rendered.addAttributes([
                    .foregroundColor: textColor,
                    .paragraphStyle: paragraph
                ], range: fullRange)
                return rendered
            } catch {
                debugLog("markdown attributed render failed: \(error.localizedDescription)")
            }
        }

        return NSAttributedString(
            string: markdown,
            attributes: [
                .foregroundColor: textColor,
                .font: NSFont.systemFont(ofSize: 14),
                .paragraphStyle: paragraph
            ]
        )
    }

    private func loadSelectedMarkdownIfNeeded(force: Bool = false) {
        guard let doc = selectedDocument() else {
            lastMarkdownRenderKey = ""
            markdownLoadGeneration += 1
            let empty = "暂无账号。请在“账号管理”中添加微博 UID。"
            setMarkdownPreview(empty, baseURL: URL(fileURLWithPath: serviceDir))
            showRenderedMarkdown()
            markdownWebView.loadHTMLString(renderedMarkdownPage(empty), baseURL: nil)
            return
        }
        selectedAccountUID = "\(doc.platform):\(doc.uid)"
        let renderKey = markdownRenderKey(for: doc)
        if !force && renderKey == lastMarkdownRenderKey {
            return
        }
        lastMarkdownRenderKey = renderKey
        markdownLoadGeneration += 1
        let generation = markdownLoadGeneration

        let deliveryState: String
        if !doc.deliveryEnabled {
            deliveryState = "投递未启用"
        } else if doc.deliveryOK == true {
            deliveryState = "投递正常"
        } else {
            deliveryState = "投递异常：待处理 \(doc.pendingCount)，失败 \(doc.failedCount)，结果未知 \(doc.deliveryUnknownCount)"
        }
        let fetchState = doc.fetchOK ? "抓取正常" : "抓取异常"
        let header = [
            "\((doc.platform == "xueqiu" ? "雪球" : "微博"))｜\(doc.screenName)（\(doc.uid)）",
            "状态：\(fetchState) · \(deliveryState)    最后检查：\(doc.finishedAt)",
            "博文数：\(doc.posts)    本轮新增：\(doc.newPosts)    最新发布时间：\(doc.latestPostAt)",
            doc.error.map { "错误：\($0)" } ?? "",
            "文件：\(doc.markdownPath)",
            ""
        ].filter { !$0.isEmpty }.joined(separator: "\n")

        markdownTextView.string = "正在后台读取并渲染 \(doc.screenName) 的内容…"
        showMarkdownFallback()
        let path = doc.markdownPath
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let body = path.isEmpty ? nil : try? String(contentsOfFile: path, encoding: .utf8)
            let document = body.map { header + "\n" + $0 }
                ?? header + "\n暂未找到该账号的 Markdown 汇总。可以先点击“立即运行一次”生成。"
            let page = renderedMarkdownPage(document)
            DispatchQueue.main.async {
                guard let self, generation == self.markdownLoadGeneration else { return }
                self.markdownTextView.string = document
                self.markdownTextView.scrollToBeginningOfDocument(nil)
                self.markdownWebView.loadHTMLString(page, baseURL: nil)
            }
        }
    }

    @objc private func showWindow() {
        rebuildMenu()
        window?.makeKeyAndOrderFront(nil)
        NSApplication.shared.activate(ignoringOtherApps: true)
    }

    private func disabled(_ title: String) -> NSMenuItem {
        let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
        item.isEnabled = false
        return item
    }

    private func item(_ title: String, _ selector: Selector) -> NSMenuItem {
        let item = NSMenuItem(title: title, action: selector, keyEquivalent: "")
        item.target = self
        return item
    }

    @objc private func runNow() {
        guard !isServiceCommandRunning else { return }
        isServiceCommandRunning = true
        actionMessage = "正在立即运行一次..."
        actionLabel.stringValue = actionMessage
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let output = run("/bin/zsh", [serviceTool, "start"])
            let latest = serviceStatus()
            DispatchQueue.main.async {
                guard let self else { return }
                self.isServiceCommandRunning = false
                self.cachedServiceStatus = latest
                self.serviceStatusLoaded = true
                self.actionMessage = output.contains("Started") ? "已触发立即运行。" : "立即运行命令已执行。"
                self.rebuildMenu(requestStatusRefresh: false)
            }
        }
    }

    @objc private func enableService() {
        guard !isServiceCommandRunning else { return }
        isServiceCommandRunning = true
        actionMessage = "正在启用自动运行..."
        actionLabel.stringValue = actionMessage
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let output = run("/bin/zsh", [serviceTool, "enable"])
            let latest = serviceStatus()
            DispatchQueue.main.async {
                guard let self else { return }
                self.isServiceCommandRunning = false
                self.cachedServiceStatus = latest
                self.serviceStatusLoaded = true
                self.actionMessage = output.contains("Enabled") || output.contains("Installed") ? "已启用自动运行。下次登录会自动启动。" : "启用命令已执行。"
                self.rebuildMenu(requestStatusRefresh: false)
            }
        }
    }

    @objc private func disableService() {
        guard !isServiceCommandRunning else { return }
        isServiceCommandRunning = true
        actionMessage = "正在禁用自动运行..."
        actionLabel.stringValue = actionMessage
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let output = run("/bin/zsh", [serviceTool, "disable"])
            let latest = serviceStatus()
            DispatchQueue.main.async {
                guard let self else { return }
                self.isServiceCommandRunning = false
                self.cachedServiceStatus = latest
                self.serviceStatusLoaded = true
                self.actionMessage = output.contains("Disabled") ? "已禁用自动运行。后台任务不会再自动启动。" : "禁用命令已执行。"
                self.rebuildMenu(requestStatusRefresh: false)
            }
        }
    }

    @objc private func intervalChanged() {
        if isUpdatingIntervalPopup {
            return
        }
        let title = intervalPopup.titleOfSelectedItem ?? "1小时"
        let minutes: Int
        switch title {
        case "5分钟": minutes = 5
        case "10分钟": minutes = 10
        case "20分钟": minutes = 20
        case "30分钟": minutes = 30
        default: minutes = 60
        }
        writeSchedule(interval: minutes, jitter: 300)
        let status = cachedServiceStatus
        if status.enabled {
            guard !isServiceCommandRunning else { return }
            isServiceCommandRunning = true
            actionMessage = "正在应用每 \(title) 的运行间隔…"
            DispatchQueue.global(qos: .userInitiated).async { [weak self] in
                _ = run("/bin/zsh", [serviceTool, "start"])
                let latest = serviceStatus()
                DispatchQueue.main.async {
                    guard let self else { return }
                    self.isServiceCommandRunning = false
                    self.cachedServiceStatus = latest
                    self.serviceStatusLoaded = true
                    self.actionMessage = "已设置为每 \(title) 运行一次，随机抖动 ±5 分钟；后台服务已重启生效。"
                    self.rebuildMenu(requestStatusRefresh: false)
                }
            }
        } else {
            actionMessage = "已设置为每 \(title) 运行一次，随机抖动 ±5 分钟；启用后生效。"
            rebuildMenu(requestStatusRefresh: false)
        }
    }

    @objc private func accountSelectionChanged() {
        if isUpdatingAccountPopup {
            return
        }
        selectedAccountUID = accountPopup.selectedItem?.representedObject as? String
        loadSelectedMarkdownIfNeeded(force: true)
    }

    @objc private func openReport() {
        if let doc = selectedDocument(),
           !doc.markdownPath.isEmpty,
           FileManager.default.fileExists(atPath: doc.markdownPath) {
            NSWorkspace.shared.open(URL(fileURLWithPath: doc.markdownPath))
        } else {
            NSWorkspace.shared.open(URL(fileURLWithPath: accountsDir))
        }
    }

    @objc private func showEmailReviews() {
        DispatchQueue.global(qos: .userInitiated).async {
            let details = emailReviewText(details: true)
            DispatchQueue.main.async {
                let alert = NSAlert()
                alert.messageText = "邮件交付与核实记录"
                alert.informativeText = "仅列异常与结案批次。已确认提交表示已发送，无法证明收件人已读。"
                let height = min(360, (NSScreen.main?.visibleFrame.height ?? 600) * 0.45)
                let scroll = NSTextView.scrollableTextView()
                scroll.frame = NSRect(x: 0, y: 0, width: 480, height: height)
                scroll.hasVerticalScroller = true
                if let view = scroll.documentView as? NSTextView {
                    view.isEditable = false
                    view.textContainerInset = NSSize(width: 10, height: 10)
                    view.font = NSFont.systemFont(ofSize: 13)
                    view.string = details
                }
                alert.accessoryView = scroll
                alert.addButton(withTitle: "关闭")
                alert.runModal()
            }
        }
    }

    @objc private func openValuationDashboard() {
        refreshValuationDashboard()
        valuationWindow?.makeKeyAndOrderFront(nil)
        NSApplication.shared.activate(ignoringOtherApps: true)
    }

    @objc private func openAndSendValuationEmail() {
        openValuationDashboard()
        sendValuationEmail()
    }

    @objc private func refreshValuationDashboard() {
        valuationRefreshGeneration += 1
        let generation = valuationRefreshGeneration
        valuationStatusLabel.stringValue = "正在读取最新估值报告…"
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let page = valuationDashboardPage()
            let summary = valuationCollectionState()["summary"] as? String
            DispatchQueue.main.async {
                guard let self, generation == self.valuationRefreshGeneration else { return }
                self.valuationWebView.loadHTMLString(
                    page,
                    baseURL: URL(fileURLWithPath: valuationReportDir)
                )
                let formatter = DateFormatter()
                formatter.dateFormat = "yyyy-MM-dd HH:mm:ss"
                self.valuationStatusLabel.stringValue = summary ?? "表格已刷新 · \(formatter.string(from: Date()))"
            }
        }
    }

    @objc private func updateValuationData() {
        guard !isValuationUpdateRunning else {
            valuationStatusLabel.stringValue = "指数更新已在运行，请勿重复启动"
            return
        }
        isValuationUpdateRunning = true
        valuationStatusLabel.stringValue = "正在分市场采集并计算中美指数，请稍候…"
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let output = run("/bin/zsh", [valuationUpdateTool])
            let summary = valuationUpdateSummary(output)
            DispatchQueue.main.async {
                guard let self else { return }
                self.isValuationUpdateRunning = false
                self.refreshValuationDashboard()
                self.valuationStatusLabel.stringValue = summary
            }
        }
    }

    @objc private func openFundPurchaseQuery() {
        if fundWindow == nil {
            let content = NSView(frame: NSRect(x: 0, y: 0, width: 1000, height: 720))
            let refresh = NSButton(title: "重新核查基金信息", target: self, action: #selector(refreshFundPurchaseData))
            refresh.frame = NSRect(x: 16, y: 670, width: 190, height: 34)
            refresh.autoresizingMask = [.minYMargin]
            content.addSubview(refresh)
            fundStatusLabel.frame = NSRect(x: 220, y: 674, width: 760, height: 26)
            fundStatusLabel.autoresizingMask = [.width, .minYMargin]
            fundStatusLabel.lineBreakMode = .byTruncatingTail
            content.addSubview(fundStatusLabel)
            fundWebView.frame = NSRect(x: 0, y: 0, width: 1000, height: 656)
            fundWebView.autoresizingMask = [.width, .height]
            fundWebView.navigationDelegate = self
            content.addSubview(fundWebView)
            fundWindow = NSWindow(contentRect: content.frame, styleMask: [.titled, .closable, .resizable, .miniaturizable], backing: .buffered, defer: false)
            fundWindow?.title = "基金购买查询 · 渠道、代码、费率与额度"
            fundWindow?.contentMinSize = NSSize(width: 620, height: 460)
            fundWindow?.isReleasedWhenClosed = false
            fundWindow?.contentView = content
            fundWindow?.center()
        }
        loadFundPurchasePage()
        fundWindow?.makeKeyAndOrderFront(nil)
        NSApplication.shared.activate(ignoringOtherApps: true)
    }

    private func loadFundPurchasePage() {
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let path = "\(valuationReportDir)/funds/latest.html"
            let page = (try? String(contentsOfFile: path, encoding: .utf8)) ?? "<html><meta charset='utf-8'><body><h1>尚无基金核查快照</h1><p>点击顶部的重新核查基金信息。查询不会隐式采集或发送消息。</p></body></html>"
            DispatchQueue.main.async {
                self?.fundWebView.loadHTMLString(page, baseURL: nil)
            }
        }
    }

    @objc private func refreshFundPurchaseData() {
        guard !isFundRefreshRunning else { return }
        isFundRefreshRunning = true
        fundStatusLabel.stringValue = "正在核查公开来源（最长180秒）…"
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let output = run("/usr/bin/python3", ["\(valuationRuntimeDir)/scripts/refresh_fund_purchase.py", "--root", "\(valuationReportDir)/funds"])
            DispatchQueue.main.async {
                guard let self else { return }
                self.isFundRefreshRunning = false
                self.fundStatusLabel.stringValue = output.contains("\"partial\"") ? "公开信息已更新；渠道费率和额度仍需核实" : "核查未完成或来源不可用，详见失败状态"
                self.loadFundPurchasePage()
            }
        }
    }

    @objc private func openValuationReportFolder() {
        NSWorkspace.shared.open(URL(fileURLWithPath: valuationReportDir))
    }

    private func valuationTop5FeishuPayload() -> [String: Any]? {
        guard let data = try? Data(contentsOf: URL(fileURLWithPath: valuationSignalsPath)),
              let digest = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return nil
        }
        let reportDate = digest["report_date"] as? String ?? "未知日期"
        let ai = digest["ai_commentary"] as? [String: Any] ?? [:]
        var content = ai["status"] as? String == "ok" ? (ai["markdown"] as? String ?? "") : ""
        if content.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            let rows = digest["top_opportunities"] as? [[String: Any]] ?? []
            let fallback = rows.enumerated().map { offset, row -> String in
                let name = row["name"] as? String ?? "未知指数"
                let score = (row["opportunity_score"] as? NSNumber)?.doubleValue ?? 0
                let median = (row["forward_6m_median_pct"] as? NSNumber)?.doubleValue ?? 0
                let adjusted = (row["confidence_adjusted_upside_pct"] as? NSNumber)?.doubleValue ?? median
                let stressDrawdown = (row["stress_drawdown_pct"] as? NSNumber)?.doubleValue ?? 0
                let recoveryRequired = (row["recovery_required_pct"] as? NSNumber)?.doubleValue ?? 0
                let pathP10 = (row["path_adverse_p10_pct"] as? NSNumber)?.doubleValue
                let severePath = (row["severe_path_drawdown_probability_pct"] as? NSNumber)?.doubleValue
                let p25 = (row["forward_6m_p25_pct"] as? NSNumber)?.doubleValue ?? 0
                let positive = (row["positive_probability_pct"] as? NSNumber)?.doubleValue ?? 0
                let rankingConfidence = row["ranking_confidence"] as? String ?? (row["confidence"] as? String ?? "未知")
                let reasons = (row["reasons"] as? [String] ?? []).joined(separator: "；")
                let risks = (row["risks"] as? [String] ?? []).joined(separator: "；")
                let downsideLabel = row["downside_metric_label"] as? String ?? "历史P25"
                let pathText = pathP10.map { String(format: "%.1f%%", $0) } ?? "不可估"
                let severeText = severePath.map { String(format: "%.1f%%", $0) } ?? "不可估"
                return String(format: "%d. %@｜稳健增长分 %.1f｜综合置信度 %@｜6个月预估 %.1f%%｜置信调整后 %.1f%%｜压力回撤 %.1f%%｜路径P10 %@｜跌超10%%概率 %@｜回本需涨 %.1f%%｜%@ %.1f%%｜正收益 %.1f%%\n原因：%@\n风险：%@", offset + 1, name, score, rankingConfidence, median, adjusted, stressDrawdown, pathText, severeText, recoveryRequired, downsideLabel, p25, positive, reasons, risks)
            }
            content = fallback.joined(separator: "\n\n")
        }
        if let fundText = digest["fund_purchase_text"] as? String, !fundText.isEmpty {
            content += "\n\n以下为已保存的购买信息快照，仅最后已知，请在购买前重新核查：\n" + fundText
        }
        let header = "数据交易日：\(reportDate)\n根本目标：资金持续稳步增长；先控制回撤、波动与误判，再考虑收益弹性。\n稳健增长分仅用于横向排序，不是上涨概率，也不构成买入指令。"
        return [
            "title": "每日指数稳健增长观察｜\(reportDate)",
            "content": "\(header)\n\n\(content)"
        ]
    }

    private func buildIndexEmailSettings() {
        let content = NSView(frame: NSRect(x: 0, y: 0, width: 640, height: 530))
        let title = NSTextField(labelWithString: "Gmail / SMTP 邮件设置")
        title.frame = NSRect(x: 26, y: 482, width: 570, height: 30)
        title.font = NSFont.boldSystemFont(ofSize: 22)
        content.addSubview(title)
        let hint = NSTextField(wrappingLabelWithString: "软件直接连接邮件服务器，无需打开邮件 App。Gmail 请开启两步验证，并使用 16 位应用专用密码。")
        hint.frame = NSRect(x: 28, y: 431, width: 584, height: 42)
        hint.font = NSFont.systemFont(ofSize: 13)
        hint.textColor = .secondaryLabelColor
        content.addSubview(hint)
        let fields: [(String, NSTextField, CGFloat)] = [
            ("发件邮箱", smtpSenderField, 389), ("收件邮箱", smtpRecipientField, 347),
            ("SMTP 服务器", smtpHostField, 305), ("端口", smtpPortField, 263),
            ("应用专用密码", smtpPasswordField, 221)
        ]
        for (name, field, y) in fields {
            let label = NSTextField(labelWithString: name)
            label.frame = NSRect(x: 28, y: y + 3, width: 112, height: 22)
            content.addSubview(label)
            field.frame = NSRect(x: 150, y: y, width: name == "端口" ? 90 : 460, height: 28)
            content.addSubview(field)
        }
        smtpSenderField.placeholderString = "你的 Gmail 地址"
        smtpPasswordField.placeholderString = "首次必填；留空保留当前账号已保存的密码"
        smtpSecurityPopup.frame = NSRect(x: 266, y: 261, width: 344, height: 32)
        smtpSecurityPopup.addItems(withTitles: ["SSL / TLS（Gmail 默认 465）", "STARTTLS（通常为 587）"])
        content.addSubview(smtpSecurityPopup)
        let privacy = NSTextField(wrappingLabelWithString: "密码单独保存在本机私密文件中，仅当前用户可读写；不会写入报告或日志。更换发件账号时需重新填写。")
        privacy.frame = NSRect(x: 150, y: 172, width: 460, height: 40)
        privacy.font = NSFont.systemFont(ofSize: 12)
        privacy.textColor = .secondaryLabelColor
        content.addSubview(privacy)
        smtpAutoButton.frame = NSRect(x: 150, y: 139, width: 450, height: 26)
        content.addSubview(smtpAutoButton)
        smtpStatusLabel.frame = NSRect(x: 28, y: 72, width: 584, height: 58)
        smtpStatusLabel.font = NSFont.systemFont(ofSize: 12)
        smtpStatusLabel.maximumNumberOfLines = 3
        content.addSubview(smtpStatusLabel)
        let help = NSButton(title: "获取应用专用密码", target: self, action: #selector(openGmailAppPasswords))
        help.frame = NSRect(x: 28, y: 24, width: 172, height: 34)
        content.addSubview(help)
        smtpCheckButton.frame = NSRect(x: 350, y: 24, width: 120, height: 34)
        smtpCheckButton.target = self
        smtpCheckButton.action = #selector(checkIndexSMTPConnection)
        content.addSubview(smtpCheckButton)
        smtpSaveButton.frame = NSRect(x: 486, y: 24, width: 124, height: 34)
        smtpSaveButton.target = self
        smtpSaveButton.action = #selector(saveIndexEmailSettings)
        content.addSubview(smtpSaveButton)
        emailSettingsWindow = NSWindow(contentRect: content.frame, styleMask: [.titled, .closable], backing: .buffered, defer: false)
        emailSettingsWindow?.title = "信息监控决策台 · 邮件设置"
        emailSettingsWindow?.contentView = content
        emailSettingsWindow?.isReleasedWhenClosed = false
        emailSettingsWindow?.center()
    }

    @objc private func openGmailAppPasswords() {
        NSWorkspace.shared.open(URL(string: "https://myaccount.google.com/apppasswords")!)
    }

    @objc private func openIndexEmailSettings() {
        if emailSettingsWindow == nil { buildIndexEmailSettings() }
        emailSettingsWindow?.makeKeyAndOrderFront(nil)
        NSApplication.shared.activate(ignoringOtherApps: true)
        guard !isSMTPSettingsRunning else { return }
        smtpStatusLabel.stringValue = "正在读取设置…"
        smtpSaveButton.isEnabled = false
        smtpCheckButton.isEnabled = false
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let data = try? Data(contentsOf: URL(fileURLWithPath: indexEmailConfigPath))
            let config = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } ?? [:]
            DispatchQueue.main.async {
                guard let self else { return }
                self.smtpSenderField.stringValue = config["sender"] as? String ?? ""
                self.smtpRecipientField.stringValue = config["recipient"] as? String ?? ""
                self.smtpHostField.stringValue = config["smtp_host"] as? String ?? "smtp.gmail.com"
                self.smtpPortField.stringValue = String(config["smtp_port"] as? Int ?? 465)
                self.smtpSecurityPopup.selectItem(at: config["smtp_security"] as? String == "starttls" ? 1 : 0)
                self.smtpPasswordField.stringValue = ""
                self.smtpAutoButton.state = config["auto_send_enabled"] as? Bool == false ? .off : .on
                self.smtpStatusLabel.stringValue = config["enabled"] as? Bool == true ? "设置已保存。修改后先保存，再检查连接；检查不会发送邮件。" : "请填写 Gmail 地址和应用专用密码，保存后检查连接。"
                self.smtpSaveButton.isEnabled = true
                self.smtpCheckButton.isEnabled = true
            }
        }
    }

    @objc private func saveIndexEmailSettings() {
        guard !isSMTPSettingsRunning && !isValuationEmailRunning else {
            smtpStatusLabel.stringValue = "请等待当前邮件任务结束后再保存设置"
            return
        }
        let sender = smtpSenderField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let recipient = smtpRecipientField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let host = smtpHostField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let password = smtpPasswordField.stringValue
        let addressPattern = "^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\\.[A-Za-z]{2,}$"
        guard sender.range(of: addressPattern, options: .regularExpression) != nil,
              recipient.range(of: addressPattern, options: .regularExpression) != nil,
              host.range(of: "^[A-Za-z0-9.-]+$", options: .regularExpression) != nil,
              host.contains("."), let port = Int(smtpPortField.stringValue), (1...65535).contains(port) else {
            smtpStatusLabel.stringValue = "请填写有效邮箱、SMTP 服务器地址与端口"
            return
        }
        let security = smtpSecurityPopup.indexOfSelectedItem == 0 ? "ssl" : "starttls"
        let auto = smtpAutoButton.state == .on
        isSMTPSettingsRunning = true
        smtpSaveButton.isEnabled = false
        smtpCheckButton.isEnabled = false
        smtpStatusLabel.stringValue = "正在保存…"
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            var result = ""
            do {
                let oldData = try? Data(contentsOf: URL(fileURLWithPath: indexEmailConfigPath))
                let old = oldData.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } ?? [:]
                var credentialPath = old["credential_file"] as? String ?? ""
                let cleanedPassword = host.lowercased() == "smtp.gmail.com" ? password.filter { !$0.isWhitespace } : password
                if cleanedPassword.isEmpty {
                    guard old["sender"] as? String == sender, !credentialPath.isEmpty,
                          FileManager.default.fileExists(atPath: credentialPath) else {
                        throw NSError(domain: "SMTP", code: 1, userInfo: [NSLocalizedDescriptionKey: "请填写当前发件账号的应用专用密码"])
                    }
                } else {
                    if host.lowercased() == "smtp.gmail.com" && cleanedPassword.count != 16 {
                        throw NSError(domain: "SMTP", code: 1, userInfo: [NSLocalizedDescriptionKey: "Gmail 应用专用密码应为 16 位，请勿使用账号登录密码"])
                    }
                    let secretDir = "\(serviceDir)/email_credentials"
                    try FileManager.default.createDirectory(atPath: secretDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
                    try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: secretDir)
                    credentialPath = "\(secretDir)/\(UUID().uuidString).json"
                    let secret = try JSONSerialization.data(withJSONObject: ["sender": sender, "password": cleanedPassword])
                    guard FileManager.default.createFile(atPath: credentialPath, contents: secret, attributes: [.posixPermissions: 0o600]) else {
                        throw NSError(domain: "SMTP", code: 2, userInfo: [NSLocalizedDescriptionKey: "授权码保存失败，请检查配置目录权限"])
                    }
                }
                let config: [String: Any] = ["schema_version": "index-email-config-v1", "enabled": true,
                    "transport": "smtp", "sender": sender, "username": sender, "recipient": recipient,
                    "smtp_host": host, "smtp_port": port, "smtp_security": security,
                    "credential_file": credentialPath, "auto_send_enabled": auto, "timeout_seconds": 20]
                let data = try JSONSerialization.data(withJSONObject: config, options: [.prettyPrinted, .sortedKeys])
                try data.write(to: URL(fileURLWithPath: indexEmailConfigPath), options: .atomic)
                try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: indexEmailConfigPath)
                result = auto ? "已保存。早间数据补齐后及20:00使用此账号发信；请检查连接。" : "已保存。自动邮件已关闭，仍可手动发送；请检查连接。"
            } catch {
                result = (error as NSError).domain == "SMTP" ? error.localizedDescription : "保存失败，请检查配置目录权限"
            }
            let message = result
            DispatchQueue.main.async {
                guard let self else { return }
                self.smtpPasswordField.stringValue = ""
                self.isSMTPSettingsRunning = false
                self.smtpSaveButton.isEnabled = true
                self.smtpCheckButton.isEnabled = true
                self.smtpStatusLabel.stringValue = message
            }
        }
    }

    @objc private func checkIndexSMTPConnection() {
        guard !isSMTPSettingsRunning else { return }
        isSMTPSettingsRunning = true
        smtpSaveButton.isEnabled = false
        smtpCheckButton.isEnabled = false
        smtpStatusLabel.stringValue = "正在检查已保存账号的 TLS 连接与登录，不发送邮件…"
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let result = runSeparatingStderr("/usr/bin/python3", ["\(valuationRuntimeDir)/scripts/send_index_valuation_email.py", "--action", "check", "--config", indexEmailConfigPath], timeout: 30)
            let data = result.stdout.trimmingCharacters(in: .whitespacesAndNewlines).data(using: .utf8)
            let response = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } ?? [:]
            DispatchQueue.main.async {
                guard let self else { return }
                self.isSMTPSettingsRunning = false
                self.smtpSaveButton.isEnabled = true
                self.smtpCheckButton.isEnabled = true
                self.smtpStatusLabel.stringValue = response["smtp_config_ok"] as? Bool == true ? "连接和登录成功，未发送邮件。可使用“发送详版邮件”预览后发送。" : response["error"] as? String ?? "连接检查失败，请检查网络和应用专用密码"
            }
        }
    }

    @objc private func sendValuationEmail() {
        guard !isValuationEmailRunning else {
            valuationStatusLabel.stringValue = "邮件任务已在运行，请勿重复启动"
            return
        }
        isValuationEmailRunning = true
        valuationStatusLabel.stringValue = "正在重新采集并生成邮件预览…"
        let beijing = TimeZone(identifier: "Asia/Shanghai") ?? .current
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = beijing
        let sourceSlot = "evening" // 手动刷新重采全部市场，按实际已完成交易日筛选
        let formatter = DateFormatter()
        formatter.timeZone = beijing
        formatter.dateFormat = "yyyy-MM-dd"
        let calendarDate = formatter.string(from: Date())
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self else { return }
            let readiness = run("/usr/bin/python3", ["\(valuationRuntimeDir)/scripts/send_index_valuation_email.py", "--action", "status", "--config", indexEmailConfigPath])
            guard readiness.contains("\"smtp_config_ok\": true") else {
                DispatchQueue.main.async {
                    self.isValuationEmailRunning = false
                    self.valuationStatusLabel.stringValue = "请先在邮件设置中配置 Gmail / SMTP 账号"
                    self.openIndexEmailSettings()
                }
                return
            }
            let update = run("/usr/bin/env", [
                "INDEX_VALUATION_SKIP_SEND=1", "INDEX_VALUATION_SKIP_FAILURE_NOTIFY=1",
                "INDEX_VALUATION_DELIVERY_SLOT_OVERRIDE=\(sourceSlot)",
                "/bin/zsh", "\(serviceDir)/run_index_valuation_digest.sh"
            ])
            if update.contains("Error: command exited") || update.contains("already running") {
                let summary = valuationUpdateSummary(update)
                DispatchQueue.main.async {
                    self.isValuationEmailRunning = false
                    self.valuationStatusLabel.stringValue = summary + "；未发送邮件"
                }
                return
            }
            let digestName = sourceSlot == "morning" ? "latest_signals_morning.json" : "latest_signals.json"
            let prepResult = runSeparatingStderr("/usr/bin/python3", [
                "\(valuationRuntimeDir)/scripts/send_index_valuation_email.py",
                "--action", "prepare", "--digest", "\(valuationReportDir)/\(digestName)",
                "--reports", valuationReportDir,
                "--config", "\(serviceDir)/index_valuation_email_config.json",
                "--state", "\(serviceDir)/index_valuation_email_state.json",
                "--calendar-date", calendarDate, "--slot", "manual",
                "--draft-directory", "\(valuationReportDir)/email_drafts"
            ], timeout: 60)
            let lastLine = prepResult.stdout.split(separator: "\n").last
            guard prepResult.status == 0,
                  let lastLine,
                  let data = String(lastLine).data(using: .utf8),
                  let preview = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let draftPath = preview["draft_path"] as? String,
                  let recipient = preview["recipient"] as? String else {
                DispatchQueue.main.async {
                    self.isValuationEmailRunning = false
                    self.valuationStatusLabel.stringValue = "邮件预览生成失败；未发送"
                }
                return
            }
            DispatchQueue.main.async {
                guard let htmlPath = preview["html_preview_path"] as? String else {
                    self.isValuationEmailRunning = false
                    self.valuationStatusLabel.stringValue = "完整排版预览缺失；未发送"
                    return
                }
                self.showEmailPreview(htmlPath: htmlPath, draftPath: draftPath, calendarDate: calendarDate,
                                      recipient: recipient, sender: preview["sender"] as? String ?? "",
                                      uncertainCount: preview["previous_uncertain_count"] as? Int ?? 0)
            }
        }
    }

    private func showEmailPreview(htmlPath: String, draftPath: String, calendarDate: String,
                                  recipient: String, sender: String, uncertainCount: Int) {
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 840, height: 700),
                              styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = "邮件完整预览 · \(recipient)"
        window.minSize = NSSize(width: 560, height: 440)
        window.isReleasedWhenClosed = false
        window.delegate = self
        let content = NSView(frame: NSRect(x: 0, y: 0, width: 840, height: 700))
        let web = WKWebView(frame: NSRect(x: 0, y: 94, width: 840, height: 606))
        emailPreviewWebView = web
        web.navigationDelegate = self
        web.autoresizingMask = [.width, .height]
        web.configuration.defaultWebpagePreferences.allowsContentJavaScript = false
        content.addSubview(web)
        let info = NSTextField(wrappingLabelWithString: "发件：\(sender)  →  收件：\(recipient)\n" +
                               (uncertainCount > 0 ? "旧邮件有待核对状态，本次会新增发送一封；旧任务不会自动重发。" : "SMTP 直接发送 · 以上是与实际邮件一致的 HTML 正文"))
        info.frame = NSRect(x: 16, y: 44, width: 808, height: 42)
        info.autoresizingMask = [.width]
        info.font = .systemFont(ofSize: 12)
        content.addSubview(info)
        emailPreviewSendButton.frame = NSRect(x: 704, y: 10, width: 118, height: 30)
        emailPreviewSendButton.autoresizingMask = [.minXMargin]
        emailPreviewSendButton.bezelStyle = .rounded
        emailPreviewSendButton.target = self
        emailPreviewSendButton.action = #selector(confirmPreviewEmail)
        emailPreviewSendButton.isEnabled = true
        content.addSubview(emailPreviewSendButton)
        let cancel = NSButton(title: "取消", target: self, action: #selector(cancelPreviewEmail))
        cancel.frame = NSRect(x: 600, y: 10, width: 92, height: 30)
        cancel.autoresizingMask = [.minXMargin]
        cancel.bezelStyle = .rounded
        content.addSubview(cancel)
        window.contentView = content
        emailPreviewRequest = (draftPath, calendarDate, recipient)
        emailPreviewWindow = window
        web.loadFileURL(URL(fileURLWithPath: htmlPath), allowingReadAccessTo: URL(fileURLWithPath: htmlPath).deletingLastPathComponent())
        window.center()
        window.makeKeyAndOrderFront(nil)
        NSApplication.shared.activate(ignoringOtherApps: true)
        valuationStatusLabel.stringValue = "完整邮件预览已打开，确认后发送"
    }

    // Native view verification uses this application's own views and WebKit, without screen capture permissions.
    private func auditValuationDashboard(at path: String, sizes: [NSSize], results: [[String: Any]]) {
        guard let window = valuationWindow, let content = window.contentView else { return }
        guard let size = sizes.first else {
            DispatchQueue.global(qos: .utility).async {
                let payload: [String: Any] = ["checks": results, "all_passed": results.allSatisfy { $0["passed"] as? Bool == true }, "renderer": "native_AppKit_and_WKWebView"]
                if let data = try? JSONSerialization.data(withJSONObject: payload, options: [.prettyPrinted, .sortedKeys]) {
                    try? data.write(to: URL(fileURLWithPath: path), options: .atomic)
                }
                DispatchQueue.main.async { NSApplication.shared.terminate(nil) }
            }
            return
        }
        window.setContentSize(size)
        content.layoutSubtreeIfNeeded()
        let sidebar = content.subviews.first
        let buttonsVisible = sidebar?.subviews.compactMap { $0 as? NSButton }.allSatisfy { sidebar!.bounds.contains($0.frame) } ?? false
        let statusVisible = sidebar?.bounds.contains(valuationStatusLabel.frame) ?? false
        valuationWebView.evaluateJavaScript("JSON.stringify({width:innerWidth,documentWidth:document.documentElement.scrollWidth,tables:document.querySelectorAll('table').length,pegHeaders:[...document.querySelectorAll('th')].filter(e=>e.textContent==='预期PEG').length,historicalPegHeaders:[...document.querySelectorAll('th')].filter(e=>e.textContent==='历史PEG（研究代理）').length,pegCellsFit:[...document.querySelectorAll('td[style*=min-width]')].every(e=>e.scrollWidth<=e.clientWidth+1),scrollable:[...document.querySelectorAll('.table-wrap')].every(e=>e.scrollWidth>e.clientWidth),status:document.body.innerText.includes('本批') || document.body.innerText.includes('部分数据'),text:document.body.innerText.slice(0,2000)})") { [weak self] raw, error in
            guard let self else { return }
            let metrics = ((raw as? String)?.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }) ?? [:]
            let noOverflow = (metrics["documentWidth"] as? Double ?? 1) <= (metrics["width"] as? Double ?? 0) + 1
            let passed = buttonsVisible && statusVisible && noOverflow && (metrics["scrollable"] as? Bool == true) && (metrics["pegHeaders"] as? Int ?? 0) > 0 && (metrics["historicalPegHeaders"] as? Int ?? 0) > 0 && (metrics["pegCellsFit"] as? Bool == true) && error == nil
            let result: [String: Any] = ["width": size.width, "height": size.height, "buttons_visible": buttonsVisible, "status_visible": statusVisible, "web_metrics": metrics, "passed": passed]
            self.auditValuationDashboard(at: path, sizes: Array(sizes.dropFirst()), results: results + [result])
        }
    }

    private func auditEmailPreview(at path: String, sizes: [NSSize], results: [[String: Any]]) {
        guard let window = emailPreviewWindow, let web = emailPreviewWebView, let content = window.contentView else { return }
        guard let size = sizes.first else {
            DispatchQueue.global(qos: .utility).async {
                let payload: [String: Any] = ["checks": results, "all_passed": results.allSatisfy { $0["passed"] as? Bool == true }, "renderer": "installed_native_AppKit_and_WKWebView"]
                if let data = try? JSONSerialization.data(withJSONObject: payload, options: [.prettyPrinted, .sortedKeys]) {
                    try? data.write(to: URL(fileURLWithPath: path), options: .atomic)
                }
                DispatchQueue.main.async { NSApplication.shared.terminate(nil) }
            }
            return
        }
        window.setContentSize(size)
        content.layoutSubtreeIfNeeded()
        let button = emailPreviewSendButton.frame
        let footerVisible = content.bounds.contains(button) && button.maxY <= web.frame.minY
        let labelVisible = content.subviews.compactMap { $0 as? NSTextField }.allSatisfy { content.bounds.contains($0.frame) && $0.frame.maxY <= web.frame.minY }
        web.evaluateJavaScript("JSON.stringify({width:innerWidth,documentWidth:document.documentElement.scrollWidth,overflow:[...document.querySelectorAll('td,th')].filter(e=>e.scrollWidth>e.clientWidth+1).length,overview:document.body.innerText.includes('市场综述与整体配置建议'),tables:document.querySelectorAll('table').length,pegHeaders:[...document.querySelectorAll('th')].filter(e=>e.textContent==='预期PEG').length,historicalPegHeaders:[...document.querySelectorAll('th')].filter(e=>e.textContent==='历史PEG（研究代理）').length,pegCellsFit:[...document.querySelectorAll('td[style*=min-width]')].every(e=>e.scrollWidth<=e.clientWidth+1),scrollable:document.documentElement.scrollHeight>innerHeight})") { [weak self] raw, error in
            guard let self else { return }
            let text = raw as? String ?? "{}"
            let metrics = (text.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }) ?? [:]
            let noOverflow = (metrics["documentWidth"] as? Double ?? 1) <= (metrics["width"] as? Double ?? 0) + 1
            let passed = footerVisible && labelVisible && noOverflow && (metrics["overflow"] as? Int == 0) && (metrics["overview"] as? Bool == true) && error == nil
            let result: [String: Any] = ["content_width": content.bounds.width, "content_height": content.bounds.height,
                                         "button_visible": footerVisible, "recipient_visible": labelVisible,
                                         "web_metrics": metrics, "passed": passed]
            self.auditEmailPreview(at: path, sizes: Array(sizes.dropFirst()), results: results + [result])
        }
    }

    @objc private func cancelPreviewEmail() {
        emailPreviewWindow?.close()
    }

    func windowWillClose(_ notification: Notification) {
        guard let window = notification.object as? NSWindow, window === emailPreviewWindow else { return }
        emailPreviewWindow = nil
        if emailPreviewSendButton.isEnabled {
            emailPreviewRequest = nil
            isValuationEmailRunning = false
            valuationStatusLabel.stringValue = "已取消，邮件未发送"
        }
    }

    @objc private func confirmPreviewEmail() {
        guard let request = emailPreviewRequest, !request.path.isEmpty, emailPreviewSendButton.isEnabled else { return }
        emailPreviewSendButton.isEnabled = false
        valuationStatusLabel.stringValue = "正在通过 SMTP 直接发送…"
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let result = run("/usr/bin/python3", [
                "\(valuationRuntimeDir)/scripts/send_index_valuation_email.py",
                "--action", "send-draft", "--config", "\(serviceDir)/index_valuation_email_config.json",
                "--state", "\(serviceDir)/index_valuation_email_state.json",
                "--calendar-date", request.calendarDate, "--slot", "manual", "--draft", request.path
            ])
            DispatchQueue.main.async {
                guard let self else { return }
                self.emailPreviewWindow?.close()
                self.emailPreviewRequest = nil
                self.isValuationEmailRunning = false
                self.valuationStatusLabel.stringValue = result.contains("\"email_delivery_ok\": true")
                    ? "邮件服务器已接受：\(request.recipient)；请查看收件箱"
                    : "邮件发送未确认；请检查邮件状态与指数日志"
            }
        }
    }

    @objc private func openLogs() {
        NSWorkspace.shared.open(URL(fileURLWithPath: "\(serviceDir)/logs"))
    }

    @objc private func openCookieConfig() {
        if cookieWindow == nil {
            buildCookieWindow()
        }
        weiboCookieTextView.string = loadWeiboCookie()
        xueqiuCookieTextView.string = loadEnvValue("XUEQIU_COOKIE")
        cookieWindow?.makeKeyAndOrderFront(nil)
        NSApplication.shared.activate(ignoringOtherApps: true)
    }

    @objc private func pasteWeiboCookie() {
        if let text = NSPasteboard.general.string(forType: .string) {
            weiboCookieTextView.string = text.trimmingCharacters(in: .whitespacesAndNewlines)
            cookieWindow?.makeFirstResponder(weiboCookieTextView)
            weiboCookieTextView.selectAll(nil)
        } else {
            showAlert(title: "剪贴板为空", message: "没有可粘贴的 Cookie。")
        }
    }

    @objc private func saveWeiboCookieSettings() {
        let weiboCookie = weiboCookieTextView.string
        let xueqiuCookie = xueqiuCookieTextView.string
        saveWeiboCookie(weiboCookie)
        saveEnvValue("XUEQIU_COOKIE", xueqiuCookie)
        actionMessage = "已保存平台 Cookie。"
        rebuildMenu()
    }

    @objc private func clearWeiboCookie() {
        weiboCookieTextView.string = ""
        xueqiuCookieTextView.string = ""
        saveWeiboCookie("")
        saveEnvValue("XUEQIU_COOKIE", "")
        actionMessage = "已清空平台 Cookie。"
        rebuildMenu()
    }

    @objc private func openFeishuConfig() {
        refreshFeishuConfigWindow()
        feishuWindow?.makeKeyAndOrderFront(nil)
        NSApplication.shared.activate(ignoringOtherApps: true)
    }

    @objc private func saveFeishuSettings() {
        let appID = feishuAppIDField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let appSecret = feishuAppSecretField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let receiverEmail = feishuReceiverEmailField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let oldConfig = loadFeishuConfig()
        let enabled = feishuAutoSendButton.state == .on
        let officialReady = !(appID.isEmpty || appSecret.isEmpty || receiverEmail.isEmpty)
        if enabled && !officialReady {
            actionMessage = "请填写 App ID、App Secret 和接收邮箱后启用官方机器人。"
            rebuildMenu()
            return
        }
        let autoAfter: String
        if enabled && !oldConfig.autoSendEnabled {
            autoAfter = ISO8601DateFormatter().string(from: Date())
        } else {
            autoAfter = oldConfig.autoSendAfter
        }
        saveFeishuConfig(FeishuConfig(appID: appID, appSecret: appSecret, receiverID: receiverEmail, receiverIDType: "email", autoSendEnabled: enabled, autoSendAfter: autoAfter))
        actionMessage = officialReady ? (enabled ? "已保存官方机器人配置，并开启自动发送。" : "已保存官方机器人配置。") : "请补全官方机器人配置。"
        autoFeishuButton.state = enabled ? .on : .off
        rebuildMenu()
    }

    @objc private func openDeepSeekConfig() {
        refreshDeepSeekConfigWindow()
        deepseekWindow?.makeKeyAndOrderFront(nil)
        NSApplication.shared.activate(ignoringOtherApps: true)
    }

    @objc private func pasteDeepSeekApiKey() {
        if let text = NSPasteboard.general.string(forType: .string) {
            deepseekApiKeyField.stringValue = text.trimmingCharacters(in: .whitespacesAndNewlines)
            deepseekApiKeyField.selectText(nil)
        } else {
            showAlert(title: "剪贴板为空", message: "没有可粘贴的 API Key。")
        }
    }

    @objc private func saveDeepSeekSettings() {
        let apiKey = deepseekApiKeyField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let baseURL = deepseekBaseURLField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let model = deepseekModelField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let enabled = deepseekEnabledButton.state == .on
        if enabled && apiKey.isEmpty {
            actionMessage = "请先填写 DeepSeek API Key，再启用 DeepSeek 分析。"
            rebuildMenu()
            return
        }
        saveDeepSeekConfig(
            DeepSeekConfig(
                enabled: enabled,
                apiKey: apiKey,
                apiKeyEnv: "DEEPSEEK_API_KEY",
                baseURL: baseURL,
                model: model,
                timeout: 120
            )
        )
        actionMessage = enabled ? "已保存 DeepSeek 配置。后续文字汇总会优先由 DeepSeek 生成。" : "已保存 DeepSeek 配置，但当前未启用。"
        rebuildMenu()
    }

    @objc private func disableDeepSeekSettings() {
        var config = loadDeepSeekConfig()
        config.enabled = false
        saveDeepSeekConfig(config)
        deepseekEnabledButton.state = .off
        actionMessage = "已关闭 DeepSeek 分析，后续会使用本地规则兜底。"
        rebuildMenu()
    }

    @objc private func toggleAutoFeishu() {
        var config = loadFeishuConfig()
        let enabled = autoFeishuButton.state == .on
        let officialReady = !config.appID.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && !config.appSecret.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && !config.receiverID.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        if enabled && !officialReady {
            autoFeishuButton.state = .off
            actionMessage = "请先在“动态飞书设置”填写 App ID、App Secret 与接收邮箱。"
            rebuildMenu()
            openFeishuConfig()
            return
        }
        config.autoSendEnabled = enabled
        if enabled {
            config.autoSendAfter = ISO8601DateFormatter().string(from: Date())
            actionMessage = "已开启飞书自动发送：只发送此刻之后发布的新微博。"
        } else {
            actionMessage = "已关闭飞书自动发送。"
        }
        saveFeishuConfig(config)
        feishuAutoSendButton.state = enabled ? .on : .off
        rebuildMenu()
    }

    @objc private func sendSelectedMarkdownToFeishu() {
        let config = loadFeishuConfig()
        let officialReady = !config.appID.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && !config.appSecret.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && !config.receiverID.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        guard officialReady else {
            actionMessage = "请先在“动态飞书设置”填写 App ID、App Secret 与接收邮箱。"
            rebuildMenu()
            openFeishuConfig()
            return
        }
        guard let doc = selectedDocument() else {
            actionMessage = "当前没有可发送的账号。"
            rebuildMenu()
            return
        }
        let destination = "官方应用机器人 -> \(config.receiverID)"
        guard confirmFeishuSend(doc: doc, destination: destination) else {
            actionMessage = "已取消发送飞书。"
            rebuildMenu()
            return
        }
        postToOfficialFeishu(config: config, payload: feishuNotificationPayload(doc: doc))
    }

    @objc private func openAccountConfig() {
        refreshAccountList()
        accountWindow?.makeKeyAndOrderFront(nil)
        NSApplication.shared.activate(ignoringOtherApps: true)
    }

    @objc private func openRawAccountConfig() {
        NSWorkspace.shared.open(URL(fileURLWithPath: accountsConfigPath))
        NSWorkspace.shared.open(URL(fileURLWithPath: xueqiuAccountsConfigPath))
    }

    @objc private func addOrUpdateAccount() {
        let uid = accountUidField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let name = accountNameField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let platform = accountPlatformPopup.titleOfSelectedItem == "雪球" ? "xueqiu" : "weibo"
        guard !uid.isEmpty else {
            actionMessage = "请先填写用户 ID。"
            rebuildMenu()
            return
        }
        let finalName = name.isEmpty ? uid : name
        let newAccount = WeiboAccount(
            platform: platform,
            uid: uid,
            screenName: finalName,
            enabled: accountEnabledButton.state == .on,
            cookieEnv: platform == "xueqiu" ? "XUEQIU_COOKIE" : "WEIBO_COOKIE"
        )
        accountFileQueue.async { [weak self] in
            let result = Result { try updateAccount(newAccount) }
            DispatchQueue.main.async {
                guard let self else { return }
                switch result {
                case .success:
                    if self.accountUidField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines) == uid {
                        self.accountUidField.stringValue = ""
                        self.accountNameField.stringValue = ""
                    }
                    self.refreshAccountList()
                    self.actionMessage = "已保存账号 \(finalName)，点“立即运行一次”开始抓取。"
                case .failure(let error):
                    self.actionMessage = "账号保存失败，请检查配置文件。"
                    let alert = NSAlert(error: error)
                    alert.messageText = self.actionMessage
                    if let window = self.accountWindow { alert.beginSheetModal(for: window) }
                }
                self.rebuildMenu()
            }
        }
    }

    @objc private func refresh() {
        rebuildMenu()
        showWindow()
    }

    @objc private func quit() {
        debugLog("quit requested")
        NSApplication.shared.terminate(nil)
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.run()
