import SwiftUI

struct RecoveryButton: View {
    let cid: String
    @EnvironmentObject private var panels: WorkspacePanels
    var body: some View {
        Button("会话恢复") {
            panels.present { close in RecoveryView(cid: cid, close: close).id(cid) }
        }
    }
}

private struct MemoryJob: Decodable, Identifiable {
    var id: Int { seq }
    let seq: Int
    let turn_id, status, error_code: String
    let attempts: Int
    var label: String {
        if error_code == "memory_provider_unavailable" { return "模型服务暂不可用" }
        if error_code == "memory_validation_failed" { return "记忆来源校验失败" }
        switch status {
        case "failed": return "提取失败，等待重试"
        case "running": return "正在验证"
        default: return "等待验证"
        }
    }
}
private struct MemoryPage: Decodable {
    struct Version: Decodable { let version: Int }
    let version: Version
    let jobs: [MemoryJob]
}
private struct RecoveryIssue: Decodable, Identifiable {
    var id: String { kind + reference }
    let kind, reference, status, error_code: String
    let updated_at: Double
    var label: String {
        if kind == "engineering" { return "工程执行待核对" }
        return status == "unknown" ? "平台送达结果未知" : "已核实未送达"
    }
    var actions: [String] {
        if kind == "engineering" { return ["note", "close_interrupted"] }
        if status == "unknown" { return ["note", "confirm_sent", "confirm_not_sent"] }
        return ["retry_not_sent"]
    }
    static func label(_ action: String) -> String {
        switch action {
        case "confirm_sent": return "确认已送达"
        case "confirm_not_sent": return "确认未送达"
        case "close_interrupted": return "关闭已中断任务"
        case "retry_not_sent": return "按原身份重试"
        default: return "登记依据"
        }
    }
}
private struct ReviewNote: Decodable {
    let reference, evidence, decision: String
    let created_at: Double
}
private struct RecoveryPage: Decodable {
    let issues: [RecoveryIssue]
    let history: [ReviewNote]
}
private struct RetryReceipt: Decodable { let accepted: Bool }

struct RecoveryView: View {
    @EnvironmentObject var model: DesktopModel
    let cid: String
    let close: () -> Void
    @State private var page: RecoveryPage?
    @State private var memory: MemoryPage?
    @State private var generation = -1
    @State private var busy = false
    @State private var error: String?
    @State private var notes: [String: String] = [:]
    @State private var selectedIssue: RecoveryIssue?
    @State private var action = ""
    @State private var confirming = false
    @State private var reviewIDs: [String: String] = [:]
    private var current: Bool {
        model.connected && model.selection == cid && model.connectionGeneration == generation
    }
    private var path: String { DesktopModel.conversationPath(cid) }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text("会话恢复").font(.headline)
                Spacer()
                Button("关闭", action: close).keyboardShortcut(.cancelAction)
            }
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    if let memory {
                        Text("已验证记忆 · 版本 \(memory.version.version)").font(.subheadline)
                        ForEach(memory.jobs.filter { $0.status != "succeeded" }) { job in
                            VStack(alignment: .leading, spacing: 4) {
                                HStack {
                                    Text("第 \(job.seq) 项 · \(job.label) · \(job.attempts) 次尝试")
                                    Spacer()
                                    if job.status == "failed" {
                                        Button("重试记忆") { Task { await retry(job) } }.accessibilityIdentifier("retry-memory-\(job.seq)")
                                    }
                                }
                                Text(job.turn_id).font(.caption.monospaced()).textSelection(.enabled)
                            }
                        }
                        Divider()
                    }
                    if let page {
                        if page.issues.isEmpty { Text("工程与送达均无待核对事项。").foregroundStyle(.secondary) }
                        ForEach(page.issues) { issue in
                            VStack(alignment: .leading, spacing: 7) {
                                Text(issue.label).fontWeight(.medium)
                                Text(issue.reference).font(.caption.monospaced()).textSelection(.enabled)
                                GlassTextField(prompt: "核对依据或平台回执编号", text: Binding(
                                    get: { notes[issue.id] ?? "" }, set: { notes[issue.id] = $0 }))
                                HStack {
                                    ForEach(issue.actions, id: \.self) { choice in
                                        Button(RecoveryIssue.label(choice)) {
                                            selectedIssue = issue; action = choice; confirming = true
                                        }
                                    }
                                }.disabled((notes[issue.id] ?? "").trimmingCharacters(in: .whitespacesAndNewlines).count < 4)
                            }
                            Divider()
                        }
                        if !page.history.isEmpty { Text("最近核对").font(.subheadline) }
                        ForEach(Array(page.history.enumerated()), id: \.offset) { entry in
                            Text(RecoveryIssue.label(entry.element.decision) + " · " + entry.element.evidence)
                                .textSelection(.enabled)
                        }
                    } else if error == nil { ProgressView() }
                }.frame(maxWidth: .infinity, alignment: .leading)
            }.disabled(busy || !current)
        }.padding(24).frame(width: 620, height: 460)
        .task(id: model.connectionGeneration) {
            generation = model.connectionGeneration
            while current && !Task.isCancelled {
                if !busy { await reload() }
                try? await Task.sleep(nanoseconds: 2_000_000_000)
            }
        }
        .confirmationDialog(RecoveryIssue.label(action), isPresented: $confirming) {
            Button(RecoveryIssue.label(action)) {
                if let issue = selectedIssue { Task { await review(issue, action: action) } }
            }
        } message: {
            Text(action == "close_interrupted" ? "确认进程退出后，将结束跟踪、释放执行槽并向原会话报告结果。"
                 : action == "confirm_sent" ? "核实本段已送达后，队列可继续发送后续分段。"
                 : action == "retry_not_sent" ? "将使用原接收人和发送身份重新排队。" : "核对依据将保存在本会话。")
        }
    }

    @MainActor private func reload() async {
        let epoch = generation
        do {
            let updated: RecoveryPage = try await model.request(path + "/recovery")
            let jobs: MemoryPage? = model.memoryRetryAvailable ? try await model.request(path + "/memory-status") : nil
            guard current && epoch == generation && !Task.isCancelled else { return }
            page = updated; memory = jobs
        } catch {
            if current && epoch == generation && !Task.isCancelled { self.error = error.localizedDescription }
        }
    }

    @MainActor private func retry(_ job: MemoryJob) async {
        guard current && !busy else { return }
        busy = true; error = nil
        defer { busy = false }
        do {
            let _: RetryReceipt = try await model.request(path + "/memory/\(job.seq)/retry", method: "POST")
        } catch { if current { self.error = error.localizedDescription } }
        if current { await reload() }
    }

    @MainActor private func review(_ issue: RecoveryIssue, action: String) async {
        guard current && !busy else { return }
        busy = true; error = nil
        defer { busy = false }
        do {
            let key = [issue.id, String(issue.updated_at), action, notes[issue.id] ?? ""].joined(separator: "\u{0}")
            let requestID = reviewIDs[key] ?? UUID().uuidString
            reviewIDs[key] = requestID
            let body = try JSONSerialization.data(withJSONObject: ["request_id": requestID, "kind": issue.kind,
                "reference": issue.reference, "observed_at": issue.updated_at, "action": action, "evidence": notes[issue.id] ?? ""])
            let _: Saved = try await model.request(path + "/recovery", method: "POST", body: body)
            if current { notes[issue.id] = nil; reviewIDs[key] = nil }
        } catch { if current { self.error = error.localizedDescription } }
        if current { await reload() }
    }
}
