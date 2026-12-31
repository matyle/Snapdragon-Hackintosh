// SPDX-License-Identifier: MIT
// X1EUpdater.app — Native macOS Menu Bar & Window GUI for Snapdragon X1E Closed-Loop OTA
import AppKit
import Foundation
import SwiftUI
@preconcurrency import UserNotifications

struct StagedMeta: Codable {
    var version: String?
    var commit: String?
    var seq: UInt64?
    var request_id: String?
    var mode: Int?
    var target_entry_id: String?
    var total_bytes: Int?
    var total_chunks: Int?
    var staged_utc: String?
    var applied_and_cleaned: Bool?
}

struct TargetStatus: Codable {
    var hostname: String?
    var running_kernel_uuid: String?
    var isc_mount: String?
    var isc_mounted: Bool?
    var isc_free_mib: Double?
    var staged_meta: StagedMeta?
    var auto_cleaned_applied_chunks: Bool?
    var metal_bundle_sha256: String?
}

enum SourceMode: String, CaseIterable, Identifiable {
    case githubSource = "GitHub 源码追踪"
    case github = "GitHub Releases"
    case lan = "自定义 HTTP/HTTPS 源"
    case localDir = "本地 OTA 目录"
    var id: String { rawValue }
}

enum ReleaseChannel: String, CaseIterable, Identifiable {
    case stable = "stable"
    case dev = "dev"
    var id: String { rawValue }

    var displayName: String {
        switch self {
        case .stable: return "正式版 (Release)"
        case .dev: return "调试版 (main / dev 分支)"
        }
    }
}

enum OtaPhase: Equatable {
    case idle
    case checking
    case downloadingAndStaging(Double, String)
    case readyToReboot(String)
    case rebootArmed(String)
    case failed(String)
}

@MainActor
final class UpdaterViewModel: ObservableObject {
    @Published var status: TargetStatus?
    @Published var macosVersionString: String = ProcessInfo.processInfo.operatingSystemVersionString
    @Published var sourceMode: SourceMode = .github
    @Published var releaseChannel: ReleaseChannel = .stable
    @Published var githubRepo: String = "sqlsec/Snapdragon-Hackintosh"
    @Published var lanURL: String = ""
    @Published var allowInsecureHTTP: Bool = false
    @Published var localOtaDir: String = ""
    @Published var forceInstall: Bool = false
    @Published var autoCheckEnabled: Bool = true {
        didSet { scheduleAutoCheck() }
    }
    @Published var launchAtLogin: Bool = false

    @Published var remoteVersion: String?
    @Published var remoteCommit: String?
    @Published var remoteChannel: String?
    @Published var remoteSizeMiB: String?
    @Published var remoteSummaryLines: [String] = []
    @Published var updateAvailable: Bool = false

    @Published var phase: OtaPhase = .idle
    @Published var consoleLog: String = ""
    @Published var showLog: Bool = false
    @Published var lastCheckTime: String = "尚未检查"
    @Published var bannerMessage: String?

    private var timer: Timer?
    private let configURL = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent(".config/x1e-ota/config.json")
    private let launchAgentURL = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/LaunchAgents/org.x1e.updater.gui.plist")

    init() {
        loadConfig()
        launchAtLogin = FileManager.default.fileExists(atPath: launchAgentURL.path)
        Task {
            await refreshStatus()
            scheduleAutoCheck()
        }
    }

    var cliPath: String {
        let sharedCli = "/usr/local/share/x1e-ota/tools/wifi-updater/remote_ota.py"
        if FileManager.default.fileExists(atPath: sharedCli) {
            return sharedCli
        }
        if FileManager.default.isExecutableFile(atPath: "/usr/local/bin/x1e-ota") {
            return "/usr/local/bin/x1e-ota"
        }
        let homeCli = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("x1e-wifi-updater/cli/tools/wifi-updater/remote_ota.py").path
        return homeCli
    }

    var hasBadge: Bool {
        if updateAvailable { return true }
        if case .readyToReboot = phase { return true }
        if case .rebootArmed = phase { return true }
        return false
    }

    func loadConfig() {
        guard let data = try? Data(contentsOf: configURL),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
        if let repo = obj["github_repo"] as? String, !repo.isEmpty {
            githubRepo = repo
        }
        if let ch = obj["channel"] as? String, let rc = ReleaseChannel(rawValue: ch) {
            releaseChannel = rc
        }
        if let url = obj["lan_url"] as? String {
            lanURL = url
            if !url.isEmpty { sourceMode = .lan }
        }
        if let allow = obj["allow_insecure_http"] as? Bool {
            allowInsecureHTTP = allow
        }
        if let localDir = obj["local_ota_dir"] as? String, !localDir.isEmpty {
            localOtaDir = localDir
        }
        if let modeRaw = obj["gui_source_mode"] as? String, let m = SourceMode(rawValue: modeRaw) {
            sourceMode = m
        }
        if let autoChk = obj["gui_auto_check"] as? Bool {
            autoCheckEnabled = autoChk
        }
    }

    func saveConfig() {
        let dir = configURL.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let trimmedRepo = githubRepo.trimmingCharacters(in: .whitespacesAndNewlines)
        let dict: [String: Any] = [
            "github_repo": trimmedRepo.isEmpty ? "sqlsec/Snapdragon-Hackintosh" : trimmedRepo,
            "channel": releaseChannel.rawValue,
            "lan_url": sourceMode == .lan ? lanURL.trimmingCharacters(in: .whitespacesAndNewlines) : "",
            "allow_insecure_http": allowInsecureHTTP,
            "local_ota_dir": localOtaDir,
            "gui_source_mode": sourceMode.rawValue,
            "gui_auto_check": autoCheckEnabled,
        ]
        if let data = try? JSONSerialization.data(withJSONObject: dict, options: [.prettyPrinted, .sortedKeys]) {
            try? data.write(to: configURL, options: .atomic)
        }
    }

    func toggleLaunchAtLogin(_ enabled: Bool) {
        launchAtLogin = enabled
        let fm = FileManager.default
        if enabled {
            try? fm.createDirectory(at: launchAgentURL.deletingLastPathComponent(), withIntermediateDirectories: true)
            let execPath = Bundle.main.executablePath ?? "/Applications/X1EUpdater.app/Contents/MacOS/X1EUpdater"
            let plist = """
            <?xml version="1.0" encoding="UTF-8"?>
            <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
            <plist version="1.0">
            <dict>
                <key>Label</key>
                <string>org.x1e.updater.gui</string>
                <key>ProgramArguments</key>
                <array>
                    <string>\(execPath)</string>
                </array>
                <key>RunAtLoad</key>
                <true/>
                <key>ProcessType</key>
                <string>Interactive</string>
            </dict>
            </plist>
            """
            try? plist.data(using: .utf8)?.write(to: launchAgentURL, options: .atomic)
        } else {
            try? fm.removeItem(at: launchAgentURL)
        }
    }

    func scheduleAutoCheck() {
        timer?.invalidate()
        guard autoCheckEnabled else { return }
        timer = Timer.scheduledTimer(withTimeInterval: 6 * 3600, repeats: true) { [weak self] _ in
            Task { @MainActor in
                await self?.checkForUpdates(silent: true)
            }
        }
    }

    func pickLocalDirectory() {
        let panel = NSOpenPanel()
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.allowsMultipleSelection = false
        panel.prompt = "选择 OTA 目录"
        panel.message = "请选择包含 update-manifest.json 的 OTA 固件包目录"
        if panel.runModal() == .OK, let url = panel.url {
            localOtaDir = url.path
            sourceMode = .localDir
            saveConfig()
            inspectLocalDirectory()
        }
    }

    func inspectLocalDirectory() {
        let manifestURL = URL(fileURLWithPath: localOtaDir).appendingPathComponent("update-manifest.json")
        guard let data = try? Data(contentsOf: manifestURL),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            remoteVersion = nil
            updateAvailable = false
            return
        }
        let ver = (obj["version"] as? String) ?? "local-bundle"
        let commit = (obj["commit"] as? String) ?? "unknown"
        let files = (obj["files"] as? [String: [String: Any]]) ?? [:]
        var totalBytes: Int64 = 0
        var lines: [String] = []
        for k in files.keys.sorted() {
            let sz = (files[k]?["size"] as? Int64) ?? Int64((files[k]?["size"] as? Int) ?? 0)
            totalBytes += sz
            let sha = String(((files[k]?["sha256"] as? String) ?? "").prefix(12))
            lines.append(String(format: "• %@ (%.2f MiB, sha256=%@)", k, Double(sz) / 1048576.0, sha))
        }
        remoteVersion = ver
        remoteCommit = commit
        remoteChannel = (obj["channel"] as? String) ?? "local"
        remoteSizeMiB = String(format: "%.2f MiB (%d 个组件)", Double(totalBytes) / 1048576.0, files.count)
        remoteSummaryLines = lines
        updateAvailable = true
        let df = DateFormatter()
        df.dateFormat = "HH:mm:ss"
        lastCheckTime = df.string(from: Date())
    }

    func refreshStatus() async {
        let (rc, out) = await runCLI(["status"])
        if rc == 0, let data = out.data(using: .utf8),
           let decoded = try? JSONDecoder().decode(TargetStatus.self, from: data) {
            status = decoded
            if decoded.auto_cleaned_applied_chunks == true, let ver = decoded.staged_meta?.version {
                bannerMessage = "已成功完成 OTA 更新（\(ver)），并自动回收 iSC 暂存空间。"
                notifyUser(title: "X1E 系统更新完成", body: "当前已运行 \(ver)，暂存分区空间已自动清理。")
            } else if let sm = decoded.staged_meta, sm.applied_and_cleaned != true, let ver = sm.version {
                phase = .readyToReboot(ver)
            }
        }
    }

    func checkForUpdates(silent: Bool = false) async {
        saveConfig()
        if sourceMode == .localDir {
            inspectLocalDirectory()
            return
        }
        if !silent {
            phase = .checking
            consoleLog = ""
        }
        var args = ["check"]
        if sourceMode == .githubSource {
            args = [
                "check-source",
                "--github-repo", githubRepo.trimmingCharacters(in: .whitespacesAndNewlines),
                "--branch", "main",
            ]
        } else if sourceMode == .github {
            args += [
                "--github-repo", githubRepo.trimmingCharacters(in: .whitespacesAndNewlines),
                "--channel", releaseChannel.rawValue,
            ]
        } else {
            args += ["--lan-url", lanURL.trimmingCharacters(in: .whitespacesAndNewlines)]
            if allowInsecureHTTP { args.append("--allow-insecure-http") }
        }
        let (rc, out) = await runCLI(args)
        consoleLog = out
        let df = DateFormatter()
        df.dateFormat = "HH:mm:ss"
        lastCheckTime = df.string(from: Date())

        if rc == 0 {
            parseCheckOutput(out)
            phase = .idle
            if updateAvailable && silent, let ver = remoteVersion {
                notifyUser(title: "发现新 X1E 固件更新", body: "新版本 \(ver) 可供下载安装。")
            }
        } else if !silent {
            let errLine = out.split(separator: "\n").last.map(String.init) ?? "检查更新失败"
            phase = .failed(errLine)
        }
        await refreshStatus()
    }

    private func parseCheckOutput(_ text: String) {
        var lines: [String] = []
        updateAvailable = text.contains("Update available")
        for raw in text.split(separator: "\n").map(String.init) {
            let trimmed = raw.trimmingCharacters(in: .whitespaces)
            if trimmed.hasPrefix("Remote version :") {
                let val = trimmed.replacingOccurrences(of: "Remote version :", with: "").trimmingCharacters(in: .whitespaces)
                remoteVersion = val.components(separatedBy: " ").first ?? val
                if let r1 = val.range(of: "commit "), let r2 = val.range(of: ",", range: r1.upperBound..<val.endIndex) {
                    remoteCommit = String(val[r1.upperBound..<r2.lowerBound])
                }
            } else if trimmed.hasPrefix("Update channel :") {
                let chVal = trimmed.replacingOccurrences(of: "Update channel :", with: "").trimmingCharacters(in: .whitespaces)
                remoteChannel = chVal.hasPrefix("dev") ? "dev" : "stable"
            } else if trimmed.hasPrefix("Bundle size    :") {
                remoteSizeMiB = trimmed.replacingOccurrences(of: "Bundle size    :", with: "").trimmingCharacters(in: .whitespaces)
            } else if trimmed.hasPrefix("- ") {
                lines.append("• " + String(trimmed.dropFirst(2)))
            }
        }
        remoteSummaryLines = lines
    }

    func stageUpdate() async {
        saveConfig()
        consoleLog = ""
        phase = .downloadingAndStaging(0.15, "正在获取固件包与清单...")

        var args = ["update", "--execute"]
        if forceInstall || sourceMode == .localDir {
            args.append("--force")
        }
        switch sourceMode {
        case .githubSource:
            phase = .failed("源码追踪模式已检测到最新提交。当前请先通过命令行或局域网构建机编好更新包后安装（自动编译管线配置中）。")
            return
        case .github:
            args += [
                "--github-repo", githubRepo.trimmingCharacters(in: .whitespacesAndNewlines),
                "--channel", releaseChannel.rawValue,
            ]
        case .lan:
            args += ["--lan-url", lanURL.trimmingCharacters(in: .whitespacesAndNewlines)]
            if allowInsecureHTTP { args.append("--allow-insecure-http") }
        case .localDir:
            guard !localOtaDir.isEmpty else {
                phase = .failed("请先选择本地 OTA 固件包目录")
                return
            }
            args += ["--from-ota-dir", localOtaDir]
        }

        let (rc, out) = await runCLIStreaming(args) { [weak self] partial in
            Task { @MainActor in
                guard let self else { return }
                self.consoleLog += partial
                self.updatePhaseFromStreamChunk(partial)
                if self.consoleLog.contains("Closed-Loop Online Update Plan") {
                    self.phase = .downloadingAndStaging(0.84, "SHA-256 & DarwinBoot 预检通过，正在写入 iSC 启动块...")
                }
                if self.consoleLog.contains("Staged & read-back verified OTA") {
                    self.phase = .downloadingAndStaging(0.98, "iSC 双重回读校验通过！")
                }
            }
        }

        if rc == 0 {
            await refreshStatus()
            let ver = remoteVersion ?? status?.staged_meta?.version ?? "最新固件"
            phase = .readyToReboot(ver)
            promptImmediateReboot(title: "固件更新已准备就绪（\(ver)）",
                                  message: "已通过 SHA-256 与 DarwinBoot 完整性预检并写入 iSC 启动邮箱。\n重启后将自动进入内存级更新器完成刷写并自动回到 macOS（全程约 1 分钟，无需按键）。")
        } else {
            let errLine = out.split(separator: "\n").last.map(String.init) ?? "写入更新失败"
            phase = .failed(errLine)
        }
    }

    private func updatePhaseFromStreamChunk(_ chunk: String) {
        let lines = chunk.split(separator: "\n", omittingEmptySubsequences: true)
        for rawLine in lines.reversed() {
            let line = rawLine.trimmingCharacters(in: .whitespaces)
            guard line.hasPrefix("[OTA_PROGRESS]") else { continue }
            var kv: [String: String] = [:]
            for token in line.dropFirst("[OTA_PROGRESS]".count).split(separator: " ") {
                let parts = token.split(separator: "=", maxSplits: 1)
                if parts.count == 2 {
                    kv[String(parts[0])] = String(parts[1])
                }
            }
            let p = kv["phase"] ?? ""
            if p == "download" {
                let pct = Double(kv["pct"] ?? "0") ?? 0
                let doneMiB = kv["done_mib"] ?? "0"
                let totalMiB = kv["total_mib"] ?? "?"
                let speed = kv["speed_mib_s"] ?? "0"
                let file = kv["file"] ?? ""
                let mapped = min(0.75, max(0.05, 0.05 + 0.70 * (pct / 100.0)))
                phase = .downloadingAndStaging(
                    mapped,
                    "正在下载 \(file)：\(doneMiB) / \(totalMiB) MiB（\(String(format: "%.0f", pct))%，\(speed) MiB/s）"
                )
                return
            } else if p == "verify" {
                phase = .downloadingAndStaging(0.78, "下载完成，正在校验 SHA-256 与 DarwinBoot 完整性...")
                return
            }
        }
    }

    func armOneShotMode(subcommand: String, label: String) async {
        consoleLog = ""
        let (rc, out) = await runCLI([subcommand, "--execute"])
        consoleLog = out
        if rc == 0 {
            await refreshStatus()
            phase = .rebootArmed(label)
            promptImmediateReboot(title: "已准备下次启动：\(label)",
                                  message: "一次性启动邮箱已写入 iSC（不影响默认引导顺序，仅生效一次）。是否立即重启电脑？")
        } else {
            let errLine = out.split(separator: "\n").last.map(String.init) ?? "操作失败"
            phase = .failed(errLine)
        }
    }

    func promptImmediateReboot(title: String, message: String) {
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.alertStyle = .informational
        alert.messageText = title
        alert.informativeText = message
        alert.addButton(withTitle: "立即重启安装")
        alert.addButton(withTitle: "稍后手动重启")
        if alert.runModal() == .alertFirstButtonReturn {
            triggerMacOSRestart()
        }
    }

    func triggerMacOSRestart() {
        Task.detached {
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: "/bin/sh")
            proc.arguments = ["-c", "sync; sleep 1; osascript -e 'tell application \"System Events\" to restart'"]
            try? proc.run()
        }
    }

    private func notifyUser(title: String, body: String) {
        let center = UNUserNotificationCenter.current()
        center.requestAuthorization(options: [.alert, .sound]) { ok, _ in
            guard ok else { return }
            let content = UNMutableNotificationContent()
            content.title = title
            content.body = body
            let req = UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)
            center.add(req)
        }
    }

    private func buildInvocation(_ args: [String]) -> (URL, [String]) {
        if cliPath.hasSuffix(".py") {
            return (URL(fileURLWithPath: "/usr/bin/python3"), [cliPath] + args)
        }
        return (URL(fileURLWithPath: cliPath), args)
    }

    private func runCLI(_ args: [String]) async -> (Int32, String) {
        let (exe, fullArgs) = buildInvocation(args)
        return await withCheckedContinuation { cont in
            DispatchQueue.global(qos: .userInitiated).async {
                let p = Process()
                p.executableURL = exe
                p.arguments = fullArgs
                let pipe = Pipe()
                p.standardOutput = pipe
                p.standardError = pipe
                do {
                    try p.run()
                    let data = pipe.fileHandleForReading.readDataToEndOfFile()
                    p.waitUntilExit()
                    let str = String(data: data, encoding: .utf8) ?? ""
                    cont.resume(returning: (p.terminationStatus, str))
                } catch {
                    cont.resume(returning: (-1, error.localizedDescription))
                }
            }
        }
    }

    private func runCLIStreaming(_ args: [String], onChunk: @escaping @Sendable (String) -> Void) async -> (Int32, String) {
        let (exe, fullArgs) = buildInvocation(args)
        return await withCheckedContinuation { cont in
            DispatchQueue.global(qos: .userInitiated).async {
                let p = Process()
                p.executableURL = exe
                p.arguments = fullArgs
                let pipe = Pipe()
                p.standardOutput = pipe
                p.standardError = pipe
                final class Acc: @unchecked Sendable { var text = "" }
                let acc = Acc()
                pipe.fileHandleForReading.readabilityHandler = { fh in
                    let d = fh.availableData
                    guard !d.isEmpty, let s = String(data: d, encoding: .utf8) else { return }
                    acc.text += s
                    onChunk(s)
                }
                do {
                    try p.run()
                    p.waitUntilExit()
                    pipe.fileHandleForReading.readabilityHandler = nil
                    let rem = pipe.fileHandleForReading.readDataToEndOfFile()
                    if !rem.isEmpty, let s = String(data: rem, encoding: .utf8) {
                        acc.text += s
                        onChunk(s)
                    }
                    cont.resume(returning: (p.terminationStatus, acc.text))
                } catch {
                    pipe.fileHandleForReading.readabilityHandler = nil
                    cont.resume(returning: (-1, error.localizedDescription))
                }
            }
        }
    }
}

struct UpdaterMainView: View {
    @ObservedObject var vm: UpdaterViewModel

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            // Header
            HStack(spacing: 12) {
                Image(systemName: "arrow.triangle.2.circlepath.circle.fill")
                    .font(.system(size: 34))
                    .foregroundStyle(.blue)
                VStack(alignment: .leading, spacing: 2) {
                    Text("Snapdragon X1E 系统与固件更新")
                        .font(.headline)
                    Text("Lenovo Yoga Slim 7x · macOS \(vm.macosVersionString)")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Spacer()
                statusPill
            }

            if let banner = vm.bannerMessage {
                HStack {
                    Image(systemName: "checkmark.seal.fill").foregroundStyle(.green)
                    Text(banner).font(.caption)
                    Spacer()
                    Button("关闭") { vm.bannerMessage = nil }.buttonStyle(.borderless).font(.caption)
                }
                .padding(8)
                .background(Color.green.opacity(0.12), in: RoundedRectangle(cornerRadius: 8))
            }

            // Current Hardware / iSC Status Box
            GroupBox("当前运行状态") {
                VStack(alignment: .leading, spacing: 6) {
                    infoRow("内核 UUID", vm.status?.running_kernel_uuid ?? "读取中...")
                    infoRow("Adreno Metal 驱动", String((vm.status?.metal_bundle_sha256 ?? "已加载").prefix(16)))
                    if let isc = vm.status?.isc_mount {
                        let freeStr = vm.status?.isc_free_mib.map { String(format: "%.1f MiB 可用", $0) } ?? ""
                        infoRow("iSC 启动暂存卷", "\(isc) (\(freeStr))")
                    }
                    if let ver = vm.status?.staged_meta?.version {
                        let cleaned = vm.status?.staged_meta?.applied_and_cleaned == true ? "已生效并清理" : "待重启自动安装"
                        infoRow("最近暂存固件", "\(ver) — \(cleaned)")
                    }
                }
                .padding(.vertical, 4)
            }

            // Update Source Configuration
            GroupBox("更新源设置") {
                VStack(alignment: .leading, spacing: 8) {
                    Picker("模式", selection: $vm.sourceMode) {
                        ForEach(SourceMode.allCases) { m in
                            Text(m.rawValue).tag(m)
                        }
                    }
                    .pickerStyle(.segmented)

                    switch vm.sourceMode {
                    case .githubSource:
                        VStack(alignment: .leading, spacing: 6) {
                            HStack {
                                Text("GitHub 仓库:")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                                TextField("sqlsec/Snapdragon-Hackintosh", text: $vm.githubRepo)
                                    .textFieldStyle(.roundedBorder)
                            }
                            Text("直接监测上游 main 分支最新代码提交（不依赖 GitHub Release 二进制包），列出最新合入 PR 及受影响组件。")
                                .font(.system(size: 11))
                                .foregroundStyle(.secondary)
                        }
                    case .github:
                        VStack(alignment: .leading, spacing: 6) {
                            HStack {
                                Text("更新通道:")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                                Picker("", selection: $vm.releaseChannel) {
                                    ForEach(ReleaseChannel.allCases) { ch in
                                        Text(ch.displayName).tag(ch)
                                    }
                                }
                                .labelsHidden()
                                .pickerStyle(.segmented)
                                .onChange(of: vm.releaseChannel) { _, _ in
                                    vm.saveConfig()
                                }
                            }
                            HStack {
                                Text("GitHub 仓库:")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                                TextField("sqlsec/Snapdragon-Hackintosh", text: $vm.githubRepo)
                                    .textFieldStyle(.roundedBorder)
                                if vm.githubRepo != "sqlsec/Snapdragon-Hackintosh" {
                                    Button("恢复主仓库") {
                                        vm.githubRepo = "sqlsec/Snapdragon-Hackintosh"
                                        vm.saveConfig()
                                    }
                                    .font(.caption)
                                }
                            }
                            if vm.releaseChannel == .dev {
                                HStack(alignment: .top, spacing: 6) {
                                    Image(systemName: "flask.fill")
                                        .foregroundStyle(.orange)
                                        .font(.caption)
                                    Text("调试版通道（合入 main 或 dev 分支的预发布构建）：可提前体验最新特性与驱动修复，但可能存在未收敛的 Bug。如遇异常可随时通过下方「恢复与回滚」一键退回上一版内核 (macos-prev)。")
                                        .font(.system(size: 11))
                                        .foregroundStyle(.orange)
                                }
                                .padding(6)
                                .background(Color.orange.opacity(0.10), in: RoundedRectangle(cornerRadius: 6))
                            }
                        }
                    case .lan:
                        HStack {
                            Text("服务器 URL:")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                            TextField("https://example.com/ota", text: $vm.lanURL)
                                .textFieldStyle(.roundedBorder)
                            Toggle("允许局域网 HTTP", isOn: $vm.allowInsecureHTTP)
                                .font(.caption)
                        }
                    case .localDir:
                        HStack {
                            TextField("选择包含 update-manifest.json 的目录...", text: $vm.localOtaDir)
                                .textFieldStyle(.roundedBorder)
                            Button("浏览...") { vm.pickLocalDirectory() }
                        }
                    }

                    HStack {
                        Toggle("后台每 6 小时自动检查", isOn: $vm.autoCheckEnabled)
                            .font(.caption)
                        Spacer()
                        Toggle("允许强制重刷同 UUID 内核", isOn: $vm.forceInstall)
                            .font(.caption)
                        Spacer()
                        Toggle("开机启动菜单栏图标", isOn: Binding(
                            get: { vm.launchAtLogin },
                            set: { vm.toggleLaunchAtLogin($0) }
                        ))
                        .font(.caption)
                    }
                }
                .padding(.vertical, 4)
            }

            // Update Details / Progress
            GroupBox("更新详情与安装进度（上次检查：\(vm.lastCheckTime)）") {
                VStack(alignment: .leading, spacing: 8) {
                    if let rVer = vm.remoteVersion {
                        HStack {
                            Label(rVer, systemImage: "shippingbox.fill")
                                .font(.subheadline.bold())
                            if vm.remoteChannel == "dev" || (vm.sourceMode == .github && vm.releaseChannel == .dev) {
                                Text("DEV 调试版")
                                    .font(.system(size: 10, weight: .bold))
                                    .foregroundStyle(.orange)
                                    .padding(.horizontal, 5)
                                    .padding(.vertical, 1)
                                    .background(Color.orange.opacity(0.15), in: Capsule())
                            }
                            if let c = vm.remoteCommit {
                                Text("(\(c))").font(.caption).foregroundStyle(.secondary)
                            }
                            Spacer()
                            if let sz = vm.remoteSizeMiB {
                                Text(sz).font(.caption).foregroundStyle(.secondary)
                            }
                        }
                        ForEach(vm.remoteSummaryLines.prefix(6), id: \.self) { ln in
                            Text(ln).font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary)
                        }
                    } else {
                        Text("点击下方「检查更新」获取最新固件信息，或选择本地 OTA 目录。")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }

                    phaseView
                }
                .padding(.vertical, 4)
                .frame(maxWidth: .infinity, alignment: .leading)
            }

            // Action Buttons
            HStack(spacing: 10) {
                Button {
                    Task { await vm.checkForUpdates(silent: false) }
                } label: {
                    Label("检查更新", systemImage: "magnifyingglass")
                }
                .disabled(isBusy)

                Button {
                    Task { await vm.stageUpdate() }
                } label: {
                    Label("下载并准备更新", systemImage: "arrow.down.circle.fill")
                }
                .buttonStyle(.borderedProminent)
                .disabled(isBusy || (vm.sourceMode == .localDir && vm.localOtaDir.isEmpty))

                if case .readyToReboot = vm.phase {
                    Button {
                        vm.triggerMacOSRestart()
                    } label: {
                        Label("立即重启安装", systemImage: "restart.circle.fill")
                    }
                    .tint(.green)
                    .buttonStyle(.borderedProminent)
                }

                Spacer()

                Menu("恢复与回滚") {
                    Button("重启进入 Wi-Fi Recovery 恢复界面") {
                        Task { await vm.armOneShotMode(subcommand: "recovery", label: "Wi-Fi Recovery 恢复环境") }
                    }
                    Button("一键回滚至上一版内核 (macos-prev)") {
                        Task { await vm.armOneShotMode(subcommand: "rollback", label: "上一版回滚内核 (macos-prev)") }
                    }
                    Divider()
                    Button(vm.showLog ? "隐藏详细日志" : "查看详细输出日志") {
                        vm.showLog.toggle()
                    }
                }
            }

            if vm.showLog && !vm.consoleLog.isEmpty {
                ScrollView {
                    Text(vm.consoleLog)
                        .font(.system(size: 11, design: .monospaced))
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .textSelection(.enabled)
                }
                .frame(height: 110)
                .padding(6)
                .background(Color.black.opacity(0.06), in: RoundedRectangle(cornerRadius: 6))
            }
        }
        .padding(18)
        .frame(width: 560)
    }

    private var isBusy: Bool {
        if case .checking = vm.phase { return true }
        if case .downloadingAndStaging = vm.phase { return true }
        return false
    }

    @ViewBuilder
    private var statusPill: some View {
        switch vm.phase {
        case .readyToReboot(let v):
            Text("待重启: \(v)")
                .font(.caption.bold())
                .padding(.horizontal, 8).padding(.vertical, 3)
                .background(Color.green.opacity(0.2), in: Capsule())
        case .rebootArmed(let m):
            Text("已就绪: \(m)")
                .font(.caption.bold())
                .padding(.horizontal, 8).padding(.vertical, 3)
                .background(Color.orange.opacity(0.2), in: Capsule())
        default:
            if vm.updateAvailable {
                Text("有可用更新")
                    .font(.caption.bold())
                    .padding(.horizontal, 8).padding(.vertical, 3)
                    .background(Color.blue.opacity(0.2), in: Capsule())
            } else {
                Text("系统正常")
                    .font(.caption)
                    .padding(.horizontal, 8).padding(.vertical, 3)
                    .background(Color.secondary.opacity(0.15), in: Capsule())
            }
        }
    }

    @ViewBuilder
    private var phaseView: some View {
        switch vm.phase {
        case .idle:
            EmptyView()
        case .checking:
            HStack(spacing: 8) {
                ProgressView().controlSize(.small)
                Text("正在连接更新源并校验固件清单...").font(.caption)
            }
        case .downloadingAndStaging(let progress, let msg):
            VStack(alignment: .leading, spacing: 4) {
                ProgressView(value: progress, total: 1.0)
                Text(msg).font(.caption).foregroundStyle(.blue)
            }
        case .readyToReboot(let ver):
            HStack {
                Image(systemName: "checkmark.circle.fill").foregroundStyle(.green)
                Text("\(ver) 已写入 iSC 邮箱并通过回读校验！重启电脑即可全自动完成安装。")
                    .font(.caption.bold())
            }
        case .rebootArmed(let label):
            HStack {
                Image(systemName: "bolt.circle.fill").foregroundStyle(.orange)
                Text("下次重启将一次性进入：\(label)").font(.caption.bold())
            }
        case .failed(let err):
            HStack(alignment: .top) {
                Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(.red)
                Text(err).font(.caption).foregroundStyle(.red)
            }
        }
    }

    private func infoRow(_ key: String, _ val: String) -> some View {
        HStack {
            Text(key + ":").font(.caption).foregroundStyle(.secondary).frame(width: 110, alignment: .leading)
            Text(val).font(.system(size: 11.5, design: .monospaced)).lineLimit(1).truncationMode(.middle)
            Spacer()
        }
    }
}

@main
struct X1EUpdaterApp: App {
    @StateObject private var vm = UpdaterViewModel()
    @Environment(\.openWindow) private var openWindow

    var body: some Scene {
        Window("X1E 系统与固件更新", id: "updater-main") {
            UpdaterMainView(vm: vm)
        }
        .windowResizability(.contentSize)

        MenuBarExtra {
            VStack(alignment: .leading, spacing: 4) {
                Text("Snapdragon X1E 在线更新")
                    .font(.headline)
                if let ver = vm.remoteVersion, vm.updateAvailable {
                    Text("发现新版本：\(ver)")
                        .font(.caption)
                } else if case .readyToReboot(let v) = vm.phase {
                    Text("已就绪待重启：\(v)")
                        .font(.caption)
                } else {
                    Text("内核 UUID: \(String((vm.status?.running_kernel_uuid ?? "正常").prefix(13)))…")
                        .font(.caption)
                }
                Divider()
                Button("打开更新控制面板...") {
                    NSApp.activate(ignoringOtherApps: true)
                    openWindow(id: "updater-main")
                }
                Button("立即检查更新") {
                    Task {
                        await vm.checkForUpdates(silent: false)
                        NSApp.activate(ignoringOtherApps: true)
                        openWindow(id: "updater-main")
                    }
                }
                if case .readyToReboot = vm.phase {
                    Button("立即重启完成自动安装") {
                        vm.triggerMacOSRestart()
                    }
                }
                Divider()
                Button("重启进入 Wi-Fi Recovery...") {
                    NSApp.activate(ignoringOtherApps: true)
                    openWindow(id: "updater-main")
                    Task { await vm.armOneShotMode(subcommand: "recovery", label: "Wi-Fi Recovery 恢复环境") }
                }
                Button("回滚至上一版内核...") {
                    NSApp.activate(ignoringOtherApps: true)
                    openWindow(id: "updater-main")
                    Task { await vm.armOneShotMode(subcommand: "rollback", label: "上一版回滚内核 (macos-prev)") }
                }
                Divider()
                Button("退出 X1E 更新助手") {
                    NSApplication.shared.terminate(nil)
                }
            }
        } label: {
            HStack(spacing: 2) {
                Image(systemName: vm.hasBadge ? "arrow.down.circle.dotted" : "arrow.triangle.2.circlepath.circle")
                if vm.hasBadge {
                    Text("●").font(.system(size: 7))
                }
            }
        }
    }
}
