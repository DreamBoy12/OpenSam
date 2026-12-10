import SwiftUI

private struct EntryEditTarget: Identifiable {
    let row: EntryPermissionRow
    let agent: String
    var id: String { row.id }
}

@MainActor
struct EntryAgentPermissionsView: View {
    @EnvironmentObject private var model: DesktopModel
    @EnvironmentObject private var navigation: SettingsNavigation
    @State private var target: EntryEditTarget?
    @State private var error: String?
    @State private var loading = false
    @State private var saved = ""

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 20) {
                HStack(alignment: .firstTextBaseline) {
                    Text("入口与 Agent").font(.system(size: 25, weight: .semibold))
                    Spacer()
                    Button { Task { await reload() } } label: { Image(systemName: "arrow.clockwise") }
                        .buttonStyle(.borderless).help("重新载入入口权限").accessibilityLabel("重新载入入口权限")
                        .disabled(loading)
                }
                Text("为每个入口选择可用的 Agent、型号和默认回复者。点入口或交叉单元格编辑。")
                    .foregroundStyle(.secondary)
                if let error { Text(error).foregroundStyle(.red).textSelection(.enabled) }
                if !saved.isEmpty { Label(saved, systemImage: "checkmark.circle").foregroundStyle(.secondary) }
                if let rows = model.entryPermissionRows {
                    EntryPermissionMatrix(rows: rows) { row, agent in
                        saved = ""
                        target = EntryEditTarget(row: row, agent: agent)
                    }
                    if let problem = rows.compactMap(\.unavailable).first {
                        Label(problem, systemImage: "exclamationmark.triangle").font(.callout)
                    }
                    Button("管理 Agent 连接") { navigation.select(.agents) }
                        .buttonStyle(.link)
                    Text("消息须先通过聊天权限检查。可用 @别名[型号] 指定本轮回复者和型号。飞书日志的答复只保存在本机。")
                        .font(.callout).foregroundStyle(.secondary)
                } else if loading {
                    ProgressView("正在读取各入口的设置…")
                }
            }.padding(28).frame(maxWidth: 1350, alignment: .leading).frame(maxWidth: .infinity, alignment: .leading)
        }
        .task(id: model.connected) { await reload() }
        .sheet(item: $target) { target in
            EntryPermissionEditor(row: target.row, initialAgent: target.agent) { row, rule in
                try await model.saveEntryPermission(row, rule: rule)
                saved = "已保存「\(target.row.name)」"
                self.target = nil
            } reload: {
                try await model.loadEntryPermissions()
                guard let updated = model.entryPermissionRows?.first(where: { $0.id == target.row.id }) else {
                    throw APIError(message: "找不到此入口，请重新打开设置。")
                }
                return updated
            } close: { self.target = nil }
        }
    }

    private func reload() async {
        guard model.connected else { error = "请先连接本机服务，再读取入口权限。"; return }
        loading = true
        defer { loading = false }
        do { try await model.loadEntryPermissions(); error = nil }
        catch { if !Task.isCancelled { self.error = error.localizedDescription } }
    }
}

struct EntryPermissionMatrix: View {
    let rows: [EntryPermissionRow]
    let edit: (EntryPermissionRow, String) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 15) {
                Label("默认回复者", systemImage: "star.fill")
                Label("允许", systemImage: "checkmark.circle")
                Label("未允许", systemImage: "minus")
            }.font(.caption).foregroundStyle(.secondary).accessibilityElement(children: .combine)
            ScrollView(.horizontal) {
                Grid(alignment: .leading, horizontalSpacing: 0, verticalSpacing: 0) {
                    GridRow {
                        Text("交互入口").frame(width: 155, alignment: .leading)
                        ForEach(rows.first?.agents ?? [], id: \.slot) { agent in
                            Text(agent.name).frame(width: 110).lineLimit(2).multilineTextAlignment(.center)
                        }
                    }.font(.subheadline.weight(.semibold)).padding(.vertical, 10)
                    ForEach(rows) { row in
                        Divider()
                        GridRow {
                            Button { edit(row, row.rule.default_id) } label: {
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(row.name).font(.body.weight(.medium))
                                    Text("\(row.group) · \(row.status)").font(.caption).foregroundStyle(.secondary)
                                }.frame(width: 155, alignment: .leading).contentShape(Rectangle())
                            }.buttonStyle(.plain).disabled(row.unavailable != nil).padding(.vertical, 7).accessibilityLabel("编辑\(row.name)，\(row.status)")
                            ForEach(row.agents, id: \.slot) { agent in
                                let allowed = row.rule.allowed.contains(agent.id)
                                let isDefault = row.rule.default_id == agent.id
                                let status = !agent.supported ? "不支持" : !agent.configured ? "待配置" :
                                    !agent.enabled ? "已停用" : isDefault ? "默认回复者" : allowed ? "允许" : "未允许"
                                Button { edit(row, agent.id) } label: {
                                    VStack(spacing: 2) {
                                        Image(systemName: isDefault ? "star.fill" : allowed ? "checkmark.circle" : "minus")
                                            .foregroundStyle(isDefault ? Color.accentColor : .secondary)
                                        if agent.supported && !agent.configured {
                                            Text("待配置").font(.caption2).foregroundStyle(.secondary)
                                        } else if isDefault, let value = row.rule.models[agent.id]?.defaultModel {
                                            Text(value).font(.caption2).lineLimit(1).truncationMode(.middle)
                                        }
                                    }.frame(width: 110, height: 35).contentShape(Rectangle())
                                }.buttonStyle(.plain).disabled(!agent.supported)
                                    .help("\(row.name) · \(agent.name) · \(status)")
                                    .accessibilityLabel("\(row.name)，\(agent.name)，\(status)")
                            }
                        }
                    }
                }.padding(.horizontal, 12)
            }
            .background(.secondary.opacity(0.045), in: RoundedRectangle(cornerRadius: 8))
        }
    }
}

struct EntryPermissionEditor: View {
    @State private var row: EntryPermissionRow
    @State private var draft: EntryAgentRule
    @State private var id: String
    @State private var custom = ""
    @State private var busy = false
    @State private var error: String?
    @State private var confirmRestore = false
    let save: (EntryPermissionRow, EntryAgentRule?) async throws -> Void
    let reload: () async throws -> EntryPermissionRow
    let close: () -> Void

    init(row: EntryPermissionRow, initialAgent: String, save: @escaping (EntryPermissionRow, EntryAgentRule?) async throws -> Void,
         reload: @escaping () async throws -> EntryPermissionRow, close: @escaping () -> Void) {
        _row = State(initialValue: row)
        _draft = State(initialValue: row.rule)
        _id = State(initialValue: initialAgent.isEmpty ? row.agents.first?.id ?? "" : initialAgent)
        self.save = save
        self.reload = reload
        self.close = close
    }

    private var agent: EntryAgentOption? { row.agents.first { $0.id == id } }
    private var limit: EntryModelLimit { draft.models[id] ?? EntryModelLimit(allowed: [], defaultModel: "") }
    private var valid: Bool {
        let usable = Set(row.agents.filter { $0.enabled && $0.supported }.map(\.id))
        return Set(draft.allowed).isSubset(of: usable) && (draft.allowed.isEmpty ? draft.default_id.isEmpty : draft.allowed.contains(draft.default_id))
            && draft.allowed.allSatisfy { key in
                guard let limit = draft.models[key] else { return false }
                return !limit.defaultModel.isEmpty && limit.allowed.contains(limit.defaultModel)
            }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text(row.name).font(.title2.bold())
            Text(row.detail).font(.callout).foregroundStyle(.secondary)
            Picker("默认回复者", selection: $draft.default_id) {
                if draft.allowed.isEmpty || !draft.allowed.contains(draft.default_id) { Text("未选择").tag("") }
                ForEach(row.agents.filter { draft.allowed.contains($0.id) }) { Text($0.name).tag($0.id) }
            }.frame(maxWidth: 390)
            Divider()
            HStack(alignment: .top, spacing: 16) {
                VStack(alignment: .leading, spacing: 4) {
                    Text("可用 Agent").font(.headline).padding(.bottom, 4)
                    ForEach(row.agents) { option in
                        HStack(spacing: 6) {
                            Toggle("", isOn: Binding(get: { draft.allowed.contains(option.id) },
                                                     set: { allow(option, $0) })).labelsHidden()
                                .disabled(!draft.allowed.contains(option.id) && (!option.enabled || !option.supported))
                                .accessibilityLabel("允许"+option.name)
                            Button { id = option.id; custom = "" } label: {
                                Text(option.name).lineLimit(2).frame(maxWidth: .infinity, alignment: .leading)
                                    .contentShape(Rectangle())
                            }.buttonStyle(.plain)
                        }.padding(5).background(id == option.id ? Color.accentColor.opacity(0.12) : .clear, in: RoundedRectangle(cornerRadius: 5))
                    }
                }.frame(width: 175)
                Divider()
                ScrollView {
                    if let agent {
                        VStack(alignment: .leading, spacing: 9) {
                            Text(agent.name + " 的型号").font(.headline)
                            if !agent.enabled || !agent.supported {
                                Text(!agent.supported ? "飞书日志仅支持 Codex 本机只读续问。" : agent.kind == "loop" ? "请先启用内置 SAM。" : "请在设置 → Agent 中配置并启用此连接。")
                            } else if !draft.allowed.contains(id) {
                                Text("勾选左侧的 Agent 后可选择型号。")
                            } else {
                                let names = agent.models + limit.allowed.filter { !agent.models.contains($0) }
                                ForEach(names, id: \.self) { name in
                                    Toggle(name, isOn: Binding(get: { limit.allowed.contains(name) },
                                                               set: { allowModel(name, $0) }))
                                }
                                if agent.custom_models {
                                    HStack {
                                        TextField("其他型号名称", text: $custom)
                                        Button("添加") { addCustom() }.disabled(custom.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                                    }
                                } else if agent.kind == "http" {
                                    Text("这是服务接受的网关型号，内部执行模型由该服务配置。").font(.caption).foregroundStyle(.secondary)
                                }
                                Picker("默认型号", selection: Binding(get: { limit.defaultModel }, set: { value in draft.models[id]?.defaultModel = value })) {
                                    if limit.allowed.isEmpty { Text("请选择型号").tag("") }
                                    ForEach(limit.allowed, id: \.self) { Text($0).tag($0) }
                                }
                            }
                        }.frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
            }.frame(minHeight: 205, maxHeight: 280)
            ForEach(draft.allowed.filter { key in !row.agents.contains(where: { $0.id == key }) }, id: \.self) { missing in
                Button("移除已不存在的 Agent · " + missing) {
                    draft.allowed.removeAll { $0 == missing }
                    draft.models.removeValue(forKey: missing)
                    if draft.default_id == missing { draft.default_id = draft.allowed.first ?? "" }
                }
            }
            if !valid { Text("请为每个获准 Agent 选择至少一个型号，并选定默认回复者。").font(.callout).foregroundStyle(.secondary) }
            if let error {
                Text(error).foregroundStyle(.red).textSelection(.enabled)
                Button("重新载入这行并放弃当前草稿") { Task { await refresh() } }
            }
            Divider()
            HStack {
                if !row.inherited { Button("恢复原设置…") { confirmRestore = true } }
                Spacer()
                Button("取消", action: close).keyboardShortcut(.cancelAction)
                Button("保存此入口") { Task { await commit(draft) } }
                    .keyboardShortcut(.defaultAction).disabled(!valid || (!row.inherited && draft == row.rule))
            }
        }.padding(24).frame(width: 625).disabled(busy).interactiveDismissDisabled(busy || draft != row.rule)
            .confirmationDialog("恢复「\(row.name)」原先的 Agent 和型号选择？", isPresented: $confirmRestore) {
                Button("恢复原设置") { Task { await commit(nil) } }
                Button("取消", role: .cancel) {}
            }
    }

    private func allow(_ option: EntryAgentOption, _ enabled: Bool) {
        id = option.id
        custom = ""
        if enabled {
            if !draft.allowed.contains(id) { draft.allowed.append(id) }
            let first = option.model.isEmpty ? option.models.first ?? "" : option.model
            draft.models[id] = EntryModelLimit(allowed: first.isEmpty ? [] : [first], defaultModel: first)
            if draft.default_id.isEmpty { draft.default_id = id }
        } else {
            draft.allowed.removeAll { $0 == id }
            draft.models.removeValue(forKey: id)
            if draft.default_id == id { draft.default_id = draft.allowed.first ?? "" }
        }
    }
    private func allowModel(_ name: String, _ enabled: Bool) {
        var copy = limit
        if enabled {
            if !copy.allowed.contains(name) { copy.allowed.append(name) }
            if copy.defaultModel.isEmpty { copy.defaultModel = name }
        } else {
            copy.allowed.removeAll { $0 == name }
            if copy.defaultModel == name { copy.defaultModel = copy.allowed.first ?? "" }
        }
        draft.models[id] = copy
    }
    private func addCustom() {
        let name = custom.trimmingCharacters(in: .whitespacesAndNewlines)
        if !name.isEmpty { allowModel(name, true); custom = "" }
    }
    @MainActor private func commit(_ rule: EntryAgentRule?) async {
        busy = true
        defer { busy = false }
        do { try await save(row, rule) } catch { self.error = error.localizedDescription }
    }
    @MainActor private func refresh() async {
        busy = true
        defer { busy = false }
        do { row = try await reload(); draft = row.rule; custom = ""; error = nil }
        catch { self.error = error.localizedDescription }
    }
}
