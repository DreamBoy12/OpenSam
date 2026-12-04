import SwiftUI
import AppKit

private struct ListenerRule: Codable {
    var enabled: Bool
    var listed_only: Bool?
    var reaction: Bool?
    var excluded_documents: [String]
    var excluded_authors: [String]
    let revision: Int
}

private struct MessageListener: Decodable {
    struct Scope: Decodable {
        let configured: Bool
        let owner_only: Bool?
        let reaction: Bool?
        let documents: [String]?
        let authors: [String]?
        let transport: String?
        let all_mentions: Bool?
    }
    struct Reconciliation: Decodable { let documents: Int; let checked: Double; let succeeded: Bool }
    let reconciliation: Reconciliation?
    let source: String
    let rule: ListenerRule
    let scope: Scope?
    let direct_allowed: Bool?
    let state: String
    let applied: Int?
    let checked: Double?
    let event: Double?
    let result: String?
    let result_at: Double?
}

private enum Source: String, CaseIterable {
    case direct, comments, feishu, local
    var title: String {
        switch self {
        case .direct: return "飞书私聊"
        case .comments: return "飞书文档评论"
        case .feishu: return "飞书正文变更"
        case .local: return "本地 Markdown"
        }
    }
    var symbol: String {
        switch self {
        case .direct: return "bubble.left"
        case .comments: return "text.bubble"
        case .feishu: return "doc.text"
        case .local: return "folder"
        }
    }
    var message: Bool { self == .direct || self == .comments }
}

struct ExternalServicesView: View {
    @EnvironmentObject private var model: DesktopModel
    @EnvironmentObject private var navigation: SettingsNavigation
    @Environment(\.colorScheme) private var scheme: ColorScheme
    @State private var listeners: [MessageListener] = []
    @State private var watch: WatchState?
    @State private var selection: Source?
    @State private var busy = false
    @State private var reading = false
    @State private var generation = 0
    @State private var messageError: String?
    @State private var watchError: String?
    @State private var actionError: String?

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 22) {
                HStack {
                    Text("外部服务").font(.system(size: 28, weight: .semibold))
                    Spacer()
                    Button { Task { await reload() } } label: { Label("刷新状态", systemImage: "arrow.clockwise") }
                        .disabled(!model.connected || busy)
                }
                if !model.connected {
                    HStack {
                        Label("连接桌面服务后可查看接收器状态", systemImage: "link")
                        Spacer()
                        Button("连接设置") { navigation.select(.connection) }
                    }.font(.callout)
                }
                if let actionError { Text(actionError).foregroundStyle(.orange) }
                group("消息与回复", [.direct, .comments], error: messageError)
                group("文档变更", [.feishu, .local], error: watchError)
            }.padding(30).frame(maxWidth: 850).frame(maxWidth: .infinity)
        }
        .task(id: model.connected) {
            guard model.connected else { generation += 1; return }
            while !Task.isCancelled {
                await reload()
                try? await Task.sleep(nanoseconds: NSApp.isActive ? 5_000_000_000 : 20_000_000_000)
            }
        }
        .onChange(of: busy) { navigation.editingBusy = $0 }
        .onDisappear { navigation.editingBusy = false }
    }

    private func group(_ title: String, _ sources: [Source], error: String?) -> some View {
        VStack(alignment: .leading, spacing: 9) {
            Text(title).font(.headline)
            VStack(spacing: 0) {
                ForEach(sources, id: \.self) { source in
                    if source != sources.first { Divider().padding(.leading, 48) }
                    row(source)
                }
            }.workspaceGlass(in: RoundedRectangle(cornerRadius: 12))
            if model.connected, let error { Text(error).font(.caption).foregroundStyle(.orange) }
        }
    }

    private func row(_ source: Source) -> some View {
        let item = listeners.first { $0.source == source.rawValue }
        let enabled = source.message ? item?.rule.enabled : watch.map {
            $0.settings.enabled && (source == .local ? $0.settings.local : $0.settings.feishu)
        }
        let editable = source.message ? item?.scope?.configured == true : watch?.baseline == true
        let health = status(source, item)
        return VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 12) {
                Button {
                    selection = selection == source ? nil : source
                } label: {
                    HStack(spacing: 12) {
                        Image(systemName: source.symbol).font(.title3).frame(width: 23)
                        VStack(alignment: .leading, spacing: 4) {
                            Text(source.title).font(.system(size: 14, weight: .semibold))
                            Text(scope(source, item)).font(.caption).foregroundStyle(.secondary)
                        }
                        Spacer(minLength: 4)
                        VStack(alignment: .trailing, spacing: 4) {
                            Text(health.0).font(.callout.weight(.semibold)).foregroundStyle(health.1)
                            if let time = lastCheck(source, item) {
                                Text(time).font(.caption).monospacedDigit().foregroundStyle(.secondary)
                            }
                        }
                        Image(systemName: selection == source ? "chevron.up" : "chevron.down")
                            .font(.caption2).foregroundStyle(.secondary)
                    }.contentShape(Rectangle())
                }.buttonStyle(.plain).accessibilityHint("展开或收起配置")
                if model.connected && editable && (source.message ? messageError == nil : watchError == nil), let enabled {
                    Toggle(source.title, isOn: Binding(get: { enabled }, set: { value in
                        Task { await toggle(source, item, value) }
                    })).labelsHidden().toggleStyle(.switch).controlSize(.small).disabled(busy)
                } else { Image(systemName: "minus").foregroundStyle(.tertiary).frame(width: 30) }
            }.padding(14)
            if selection == source {
                Divider()
                VStack(alignment: .leading, spacing: 10) {
                    if source.message {
                        LabeledContent("最近确认", value: date(item?.checked))
                        LabeledContent("最近收到", value: date(item?.event))
                        LabeledContent("最近处理", value: item?.result.map { $0 + " · " + date(item?.result_at) } ?? "暂无回执")
                        if source == .comments, let scan = item?.reconciliation {
                            LabeledContent("轮流补查", value: "\(scan.documents) 篇已知文档")
                            LabeledContent(scan.succeeded ? "最近一次补查" : "最近一次补查失败", value: date(scan.checked))
                        }
                        if source == .direct {
                            if let item, item.scope?.configured == true {
                                Toggle("在原消息上回复「收到」", isOn: Binding(
                                    get: { item.rule.reaction ?? item.scope?.reaction ?? false },
                                    set: { value in var rule = item.rule; rule.reaction = value; Task { await update(item, rule) } }
                                )).disabled(busy || !model.connected)
                            }
                            Button("聊天权限") { navigation.select(.permissions) }
                        } else if let item, let limits = item.scope {
                            if limits.all_mentions == true {
                                Picker("评论范围", selection: Binding(get: { item.rule.listed_only ?? false }, set: { value in
                                    var rule = item.rule; rule.listed_only = value; Task { await update(item, rule) }
                                })) {
                                    Text("所有可评论的云文档").tag(false)
                                    Text("仅登记的文档与作者").tag(true)
                                }.disabled(busy || !model.connected)
                            }
                            if limits.all_mentions == true && item.rule.listed_only != true {
                                Text("任何人在飞书评论中点选 @cyberSam 即可提问。全文评论的答复会另发在同一文档，并提及提问者。")
                                    .foregroundStyle(.secondary)
                            } else {
                                choices("已授权文档", limits.documents ?? [], item, documents: true)
                                choices("已授权作者", limits.authors ?? [], item, documents: false)
                            }
                        }
                        Button("回复 Agent 设置") { navigation.select(.agents) }
                    } else {
                        if let doc = watch?.document {
                            Text(source == .local ? doc.local_path : doc.title).textSelection(.enabled)
                        }
                        let checked = source == .local ? watch?.monitor.local_checked : watch?.monitor.feishu_checked
                        LabeledContent("最近检查", value: iso(checked))
                        if source == .feishu { LabeledContent("文档修订", value: watch?.monitor.feishu_revision ?? "—") }
                        if let problem = watch?.monitor.error, !problem.isEmpty {
                            Text("最近检查：" + problem).foregroundStyle(.orange)
                        }
                        HStack {
                            Button("同步策略与记录") { navigation.select(.documentWatch) }
                            Button("回读状态") { Task { await reload() } }
                                .disabled(busy || !model.connected || enabled != true)
                        }
                    }
                }.font(.callout).padding(.horizontal, 18).padding(.vertical, 14)
            }
        }
    }

    private func choices(_ title: String, _ ids: [String], _ item: MessageListener, documents: Bool) -> some View {
        VStack(alignment: .leading) {
            Text(title).font(.caption).foregroundStyle(.secondary)
            ForEach(ids, id: \.self) { id in
                Toggle(id, isOn: Binding(get: {
                    !(documents ? item.rule.excluded_documents : item.rule.excluded_authors).contains(id)
                }, set: { enabled in
                    var rule = item.rule
                    var excluded = documents ? rule.excluded_documents : rule.excluded_authors
                    excluded.removeAll { $0 == id }
                    if !enabled { excluded.append(id) }
                    if documents { rule.excluded_documents = excluded } else { rule.excluded_authors = excluded }
                    Task { await update(item, rule) }
                })).toggleStyle(.checkbox).disabled(busy || !model.connected)
            }
        }
    }

    private func scope(_ source: Source, _ item: MessageListener?) -> String {
        guard model.connected else { return "等待连接" }
        switch source {
        case .direct: return item?.scope.map { $0.owner_only == true ? "仅本人私聊" : "按聊天权限接收" } ?? "等待接收器确认范围"
        case .comments:
            guard let item, let limits = item.scope else { return "等待接收器确认范围" }
            if limits.all_mentions == true && item.rule.listed_only != true { return "所有可评论的云文档 · 任何人 @ 提及" }
            let docs = (limits.documents ?? []).filter { !item.rule.excluded_documents.contains($0) }
            let people = (limits.authors ?? []).filter { !item.rule.excluded_authors.contains($0) }
            return "\(docs.count) 篇文档 · \(people.count) 位作者"
        case .feishu: return watch?.document?.title ?? "尚无已确认文档"
        case .local: return watch?.document.map { URL(fileURLWithPath: $0.local_path).lastPathComponent } ?? "尚无已确认文件"
        }
    }

    private func lastCheck(_ source: Source, _ item: MessageListener?) -> String? {
        let stamp: Date?
        if source.message { stamp = item?.checked.map(Date.init(timeIntervalSince1970:)) }
        else {
            stamp = (source == .local ? watch?.monitor.local_checked : watch?.monitor.feishu_checked)
                .flatMap { ISO8601DateFormatter().date(from: $0) }
        }
        return stamp.map { "上次确认 " + $0.formatted(date: Calendar.current.isDateInToday($0) ? .omitted : .abbreviated, time: .standard) }
    }

    private var healthy: Color { scheme == .dark ? Color(red: 0.48, green: 0.84, blue: 0.67) : Color(red: 0.08, green: 0.40, blue: 0.27) }
    private var attention: Color { scheme == .dark ? Color(red: 0.99, green: 0.73, blue: 0.40) : Color(red: 0.56, green: 0.30, blue: 0.04) }

    private func status(_ source: Source, _ item: MessageListener?) -> (String, Color) {
        guard model.connected else { return ("状态未知", .secondary) }
        if source.message {
            guard messageError == nil, let item else { return ("待确认", .secondary) }
            if item.scope?.configured == false { return ("未配置", .secondary) }
            if item.scope != nil && item.applied != item.rule.revision { return ("等待接收器确认", attention) }
            if !item.rule.enabled && item.scope != nil { return ("已暂停接收", .secondary) }
            if item.direct_allowed == false { return ("聊天权限已限制", attention) }
            if source == .comments, let limits = item.scope, limits.configured,
               limits.all_mentions != true || item.rule.listed_only == true {
                let docs = Set(limits.documents ?? []).subtracting(item.rule.excluded_documents)
                let authors = Set(limits.authors ?? []).subtracting(item.rule.excluded_authors)
                if docs.isEmpty || authors.isEmpty { return ("等待选择范围", attention) }
            }
            switch item.state {
            case "online": return ("接收中", healthy)
            case "polling": return ("轮询中", healthy)
            case "failed": return ("连接失败", attention)
            case "connecting": return ("连接中", attention)
            case "stopped": return ("已停止", .secondary)
            case "disabled": return ("未启用", .secondary)
            default: return ("待确认", .secondary)
            }
        }
        guard watchError == nil, let watch else { return ("待确认", .secondary) }
        let local = source == .local
        guard watch.settings.enabled && (local ? watch.settings.local : watch.settings.feishu) else { return ("已关闭", .secondary) }
        guard watch.worker_running else { return ("进程已停止", attention) }
        guard let beat = watch.monitor.worker_heartbeat.flatMap({ ISO8601DateFormatter().date(from: $0) }),
              (-120...5).contains(beat.timeIntervalSinceNow) else { return ("心跳待确认", attention) }
        if !(watch.monitor.error ?? "").isEmpty && !local { return ("检查待核对", attention) }
        switch local ? watch.monitor.local_mode : watch.monitor.feishu_mode {
        case "fsevents": return ("文件监听中", healthy)
        case "sdk": return ("事件订阅中", healthy)
        case "version-check": return ("版本轮询中", healthy)
        case "file-check": return ("指纹检查中", healthy)
        default: return ("等待生效", .secondary)
        }
    }

    private func date(_ seconds: Double?) -> String {
        seconds.map { Date(timeIntervalSince1970: $0).formatted(date: .abbreviated, time: .standard) } ?? "暂无记录"
    }
    private func iso(_ value: String?) -> String {
        guard let value, let date = ISO8601DateFormatter().date(from: value) else { return "暂无记录" }
        return date.formatted(date: .abbreviated, time: .standard)
    }

    @MainActor private func reload() async {
        guard !busy, !reading, model.connected else { return }
        let version = generation
        reading = true; defer { reading = false }
        do {
            let result: [MessageListener] = try await model.request("/external-listeners")
            guard version == generation, model.connected, !Task.isCancelled else { return }
            listeners = result
            messageError = nil
        } catch { guard version == generation, !Task.isCancelled else { return }; messageError = "无法读取消息接收器状态。请核对服务版本与连接。" }
        guard !Task.isCancelled else { return }
        if model.documentWatchAvailable {
            do {
                let result: WatchState = try await model.request("/document-watch")
                guard version == generation, model.connected, !Task.isCancelled else { return }
                watch = result; watchError = nil
            }
            catch { guard version == generation, !Task.isCancelled else { return }; watchError = "无法读取文档监听状态。" }
        } else { watch = nil; watchError = "当前服务未提供文档监听。" }
    }

    @MainActor private func update(_ item: MessageListener, _ rule: ListenerRule) async {
        guard !busy && model.connected && messageError == nil else { return }
        generation += 1
        busy = true; defer { busy = false }
        do {
            let next: MessageListener = try await model.request("/external-listeners/" + item.source, method: "PUT", body: JSONEncoder().encode(rule))
            listeners = listeners.map { $0.source == next.source ? next : $0 }
            actionError = nil
        } catch { actionError = error.localizedDescription }
    }

    @MainActor private func toggle(_ source: Source, _ item: MessageListener?, _ enabled: Bool) async {
        if let item, source.message {
            var rule = item.rule; rule.enabled = enabled
            await update(item, rule)
            return
        }
        guard var settings = watch?.settings, !busy, model.connected, watchError == nil else { return }
        if !settings.enabled {
            settings.local = false; settings.feishu = false
        }
        if source == .local { settings.local = enabled } else { settings.feishu = enabled }
        settings.enabled = settings.local || settings.feishu
        if !(settings.local && settings.feishu) {
            settings.automatic = false
            settings.allow_feishu_write = false
        }
        if !settings.enabled {
            // The stored paused policy retains a source for the existing advanced editor.
            settings.local = source == .local; settings.feishu = source == .feishu
        }
        generation += 1
        busy = true; defer { busy = false }
        do {
            watch = try await model.request("/document-watch", method: "PUT", body: JSONEncoder().encode(settings))
            actionError = nil
        } catch { actionError = error.localizedDescription }
    }

}
