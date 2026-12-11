import SwiftUI
import AppKit

struct WatchSettings: Codable, Equatable {
    var enabled: Bool
    var local: Bool
    var feishu: Bool
    var automatic: Bool
    var allow_feishu_write: Bool
    var receipt: String
    var revision: Int
}

struct WatchState: Decodable {
    let settings: WatchSettings
    let document: Document?
    let baseline: Bool
    let monitor: Monitor
    let jobs: [Job]
    let notifications_available: Bool
    let worker_running: Bool

    struct Document: Decodable {
        let title: String
        let local_path: String
        let wiki_node_token: String
    }
    struct Monitor: Decodable {
        let worker_heartbeat: String?
        let local_checked: String?
        let feishu_checked: String?
        let feishu_revision: String?
        let local_mode: String?
        let feishu_mode: String?
        let error: String?
        let request: Queued?
        struct Queued: Decodable { let at: String }
    }
    struct Delta: Decodable, Hashable { let before: String; let after: String }
    struct Graph: Decodable { let sha256: String; let concepts: [String]?; let commit: String? }
    struct Job: Decodable, Identifiable {
        let id: String
        let updated: String
        let source: String
        let status: String
        let title: String
        let url: URL
        let directory: String
        let feishu_revision: String
        let error: String?
        let receipt_error: String?
        let local_graph: Graph?
        let private_graph: Graph?
        let local_diff: [Delta]
        let feishu_diff: [Delta]
    }
}

struct DocumentWatchSettingsView: View {
    @EnvironmentObject private var model: DesktopModel
    @EnvironmentObject private var navigation: SettingsNavigation
    @State private var state: WatchState?
    @State private var draft: WatchSettings?
    @State private var busy = false
    @State private var error: String?
    @State private var savedNotice = false
    @State private var confirmLeave = false

    private var dirty: Bool {
        guard let state, let draft else { return false }
        return draft != state.settings
    }

    var body: some View {
        VStack(spacing: 0) {
            ScrollView {
                VStack(alignment: .leading, spacing: 22) {
                    VStack(alignment: .leading, spacing: 8) {
                        Text("文档同步策略").font(.system(size: 28, weight: .medium))
                        Text("监测本地与飞书文档修订并按授权触发图谱同步。").font(.system(size: 13)).foregroundStyle(.secondary)
                    }.padding(.top, 36)
                    if let error { Label(error, systemImage: "exclamationmark.circle").foregroundStyle(.orange) }
                    if let state, let value = draft {
                        controls(state, value)
                        document(state)
                        history(state)
                    } else if !model.connected {
                        Text("连接本地服务后可查看监听设置。").foregroundStyle(.secondary)
                        Button("前往连接设置") { navigation.select(.connection) }
                    } else if !model.documentWatchAvailable {
                        Text("本机配置尚未登记监听工作区。").foregroundStyle(.secondary)
                    } else if error == nil {
                        ProgressView("正在读取监听状态…").controlSize(.small)
                    }
                }.frame(maxWidth: 760, alignment: .leading).padding(.horizontal, 44).padding(.bottom, 28).frame(maxWidth: .infinity)
            }
            if let state, let draft {
                HStack(spacing: 12) {
                    StatusBadge(indicator: busy ? .busy : error != nil ? .error : savedNotice && !dirty ? .satisfied : dirty ? .listening : .idle,
                                diameter: 34, animated: busy)
                    VStack(alignment: .leading, spacing: 3) {
                        Text(dirty ? "有未保存的修改" : "监听设置").font(.system(size: 12, weight: .medium))
                        if let error {
                            Text(error).font(.caption).foregroundStyle(.orange).lineLimit(2)
                        } else if savedNotice && !dirty {
                            Text("已保存监听设置。").font(.caption).foregroundStyle(.secondary)
                        }
                    }
                    Spacer()
                    Button("放弃更改") { self.draft = state.settings; savedNotice = false }
                        .buttonStyle(.plain).foregroundStyle(.secondary).disabled(busy || !dirty)
                    Button(busy ? "正在保存…" : "保存更改") { Task { _ = await save(draft) } }
                        .buttonStyle(GlassButtonStyle(prominent: true))
                        .font(.system(size: 12, weight: .medium))
                        .disabled(busy || !dirty)
                }.frame(maxWidth: 760).padding(.horizontal, 44).padding(.vertical, 18).frame(maxWidth: .infinity)
                    .workspaceGlass(in: Rectangle(), material: .regular, bordered: false)
                    .overlay(alignment: .top) { Divider() }
            }
        }.frame(maxWidth: .infinity, maxHeight: .infinity)
        .task(id: model.documentWatchAvailable) {
            guard model.documentWatchAvailable else { state = nil; draft = nil; navigation.hasUnsavedChanges = false; return }
            while !Task.isCancelled {
                if !busy { await refresh() }
                let interval: UInt64 = NSApp.isActive ? 3_000_000_000 : 12_000_000_000
                try? await Task.sleep(nanoseconds: interval)
            }
        }
        .onChange(of: dirty) {
            navigation.hasUnsavedChanges = $0
            if $0 { savedNotice = false }
        }
        .onChange(of: busy) { navigation.editingBusy = $0 }
        .onDisappear { navigation.editingBusy = false; navigation.hasUnsavedChanges = false }
        .onChange(of: navigation.requested) { destination in
            guard destination != nil else { return }
            if dirty { confirmLeave = true } else { navigation.finishNavigation() }
        }
        .alert("保存监听设置？", isPresented: $confirmLeave) {
            Button("保存并继续") {
                Task {
                    if let draft, await save(draft) { navigation.finishNavigation() }
                    else { navigation.cancelNavigation() }
                }
            }
            Button("放弃修改", role: .destructive) { navigation.finishNavigation() }
            Button("继续编辑", role: .cancel) { navigation.cancelNavigation() }
        } message: { Text("当前文档变更监听的修改尚未保存。") }
    }

    private func controls(_ state: WatchState, _ value: WatchSettings) -> some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Toggle("文档变更监听", isOn: field(value, \.enabled)).toggleStyle(.switch).controlSize(.small)
                    .disabled(!state.baseline || busy)
                Spacer()
                Text(state.settings.enabled ? (state.worker_running ? "已开启" : "进程未连接") : "已关闭")
                    .font(.callout).foregroundStyle(.secondary)
            }
            Divider()
            HStack(spacing: 24) {
                Toggle("本地 Markdown", isOn: field(value, \.local)).toggleStyle(.switch).controlSize(.small)
                Toggle("飞书文档", isOn: field(value, \.feishu)).toggleStyle(.switch).controlSize(.small)
            }.disabled(busy)
            Toggle("自动同步与发布图谱", isOn: field(value, \.automatic)).toggleStyle(.switch).controlSize(.small).disabled(busy || !value.local || !value.feishu)
            if value.automatic {
                Toggle("授权将可核验的本地变更写回飞书", isOn: field(value, \.allow_feishu_write)).toggleStyle(.switch).controlSize(.small).disabled(busy)
            }
            HStack {
                Text("飞书私聊回执")
                GlassMenuPicker(label: "飞书私聊回执", options: ["off", "errors", "all"],
                                selection: field(value, \.receipt)) {
                    ["off": "关闭", "errors": "仅异常", "all": "完成及异常"][$0] ?? $0
                }.disabled(busy || !state.notifications_available)
            }
            if !state.notifications_available {
                Text("本机尚未配置本人私聊接收者。").font(.caption).foregroundStyle(.secondary)
            }
        }.padding(18).workspaceGlass(in: RoundedRectangle(cornerRadius: 12))
    }

    private func document(_ state: WatchState) -> some View {
        VStack(alignment: .leading, spacing: 9) {
            HStack {
                Text("已登记文档").font(.headline)
                Spacer()
                if state.baseline {
                    Button("立即检查") { Task { await execute("/check", payload: [:]) } }
                        .disabled(busy || !state.settings.enabled || state.monitor.request != nil)
                } else {
                    Button("核对并建立基线") { Task { await execute("/baseline") } }
                        .disabled(busy || state.document == nil)
                }
            }
            if let doc = state.document {
                if let url = URL(string: "https://my.feishu.cn/wiki/" + doc.wiki_node_token) {
                    Link(doc.title, destination: url)
                }
                Text(doc.local_path).font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                Text("本地 · \(state.monitor.local_mode == "fsevents" ? "FSEvents" : "指纹检查") · \(stamp(state.monitor.local_checked))")
                Text("飞书 · \(state.monitor.feishu_mode == "sdk" ? "SDK 已收到事件" : "版本检查") · \(stamp(state.monitor.feishu_checked)) · 修订 \(state.monitor.feishu_revision ?? "—")")
                if state.monitor.request != nil { Text("检查已排队").foregroundStyle(.secondary) }
                if let detail = state.monitor.error, !detail.isEmpty { Text(detail).foregroundStyle(.orange) }
            } else {
                Text("暂无可读取的试点文档。").foregroundStyle(.secondary)
            }
        }.font(.callout)
    }

    private func history(_ state: WatchState) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("处理记录").font(.headline)
            if state.jobs.isEmpty { Text("暂无变更记录").foregroundStyle(.secondary) }
            ForEach(state.jobs) { job in
                DisclosureGroup {
                    VStack(alignment: .leading, spacing: 8) {
                        Text(job.directory)
                        Text("本地图谱 · \(job.local_graph == nil ? "待处理" : "已回读")  |  私有图谱 · \(job.private_graph == nil ? "待处理" : "已回读")")
                        if let concepts = job.local_graph?.concepts, !concepts.isEmpty {
                            Text("知识点 · " + concepts.joined(separator: "、"))
                        }
                        if let commit = job.private_graph?.commit { Text("私有发布 · " + String(commit.prefix(10))) }
                        if let problem = job.error ?? job.receipt_error { Text(problem).foregroundStyle(.orange) }
                        diff("本地差异", job.local_diff)
                        diff("飞书差异", job.feishu_diff)
                        HStack {
                            Link("查看飞书原文", destination: job.url)
                            Spacer()
                            if ["pending", "failed", "review", "paused", "conflict"].contains(job.status) || job.receipt_error != nil {
                                Button("重试此版本") { Task { await execute("/check", payload: ["job": job.id]) } }
                                    .disabled(busy || !state.settings.enabled || state.monitor.request != nil)
                            }
                        }
                    }.padding(.top, 8).font(.callout).textSelection(.enabled)
                } label: {
                    HStack {
                        Text(status(job.status)).fontWeight(.medium)
                        Text(["local": "本地", "feishu": "飞书", "both": "双端"][job.source] ?? job.source)
                        Spacer()
                        Text(stamp(job.updated)).foregroundStyle(.secondary)
                    }.font(.callout)
                }.padding(12).workspaceGlass(in: RoundedRectangle(cornerRadius: 8))
            }
        }
    }

    @ViewBuilder private func diff(_ name: String, _ values: [WatchState.Delta]) -> some View {
        if !values.isEmpty {
            Text(name).fontWeight(.medium)
            ForEach(Array(values.enumerated()), id: \.offset) { _, value in
                if !value.before.isEmpty { Text("前 · " + value.before).foregroundStyle(.secondary) }
                if !value.after.isEmpty { Text("后 · " + value.after) }
            }
        }
    }

    private func status(_ value: String) -> String {
        ["complete": "双端完成", "pending": "待处理", "review": "待核对", "conflict": "冲突",
         "running": "处理中", "paused": "暂停", "failed": "失败"][value] ?? value
    }

    private func stamp(_ value: String?) -> String {
        guard let value, let date = ISO8601DateFormatter().date(from: value) else { return "尚未检查" }
        return date.formatted(date: .abbreviated, time: .shortened)
    }

    private func field(_ fallback: WatchSettings, _ key: WritableKeyPath<WatchSettings, Bool>) -> Binding<Bool> {
        Binding(get: { draft?[keyPath: key] ?? fallback[keyPath: key] }, set: { new in
            draft?[keyPath: key] = new
            if draft?.local == false || draft?.feishu == false { draft?.automatic = false }
        })
    }

    private func field(_ fallback: WatchSettings, _ key: WritableKeyPath<WatchSettings, String>) -> Binding<String> {
        Binding(get: { draft?[keyPath: key] ?? fallback[keyPath: key] }, set: { draft?[keyPath: key] = $0 })
    }

    @MainActor private func refresh() async {
        do {
            let next: WatchState = try await model.request("/document-watch")
            if draft == nil || draft == state?.settings { draft = next.settings }
            state = next
        } catch {
            if state == nil { self.error = error.localizedDescription }
        }
    }

    @MainActor private func save(_ settings: WatchSettings) async -> Bool {
        busy = true; defer { busy = false }
        do {
            let next: WatchState = try await model.request("/document-watch", method: "PUT", body: JSONEncoder().encode(settings))
            state = next; draft = next.settings; error = nil; savedNotice = true
            return true
        } catch { self.error = error.localizedDescription; return false }
    }

    @MainActor private func execute(_ suffix: String, payload: [String: String]? = nil) async {
        busy = true; defer { busy = false }
        do {
            state = try await model.request("/document-watch" + suffix, method: "POST",
                                            body: payload.map { try JSONEncoder().encode($0) }, timeout: 95)
            error = nil
        } catch { self.error = error.localizedDescription }
    }
}
