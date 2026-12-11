import SwiftUI

struct DesktopAgentSettingsView: View {
    @EnvironmentObject private var model: DesktopModel
    @EnvironmentObject private var navigation: SettingsNavigation
    @State private var draft: DesktopAgentSettings?
    @State private var selectedID: String?
    @State private var saving = false
    @State private var loading = false
    @State private var problem: String?
    @State private var saved = false
    @State private var confirmLeave = false

    private var dirty: Bool { draft != nil && draft != model.desktopAgents }

    var body: some View {
        VStack(spacing: 0) {
            ScrollView {
                VStack(alignment: .leading, spacing: 22) {
                    VStack(alignment: .leading, spacing: 8) {
                        Text("Agent").font(.system(size: 28, weight: .medium))
                        Text("选择默认回复者，或在聊天时用 @ 点名其他 Agent。").font(.system(size: 13)).foregroundStyle(.secondary)
                    }.padding(.top, 36)
                    if let problem {
                        Label(problem, systemImage: "exclamationmark.circle").font(.callout).foregroundStyle(.orange)
                    }
                    if !model.connected {
                        Text("连接本地服务后即可管理 Agent。").foregroundStyle(.secondary)
                        Button("前往连接设置") { navigation.select(.connection) }
                        if let error = model.error { Text(error).font(.callout).foregroundStyle(.orange) }
                    } else if let draft, model.desktopAgentRoutingAvailable {
                        settings(draft).disabled(saving || loading)
                    } else if loading || model.desktopAgentRoutingAvailable {
                        if loading { ProgressView("正在载入 Agent 设置…").controlSize(.small) }
                        else { Button("载入 Agent 设置") { Task { await reload() } } }
                    } else {
                        Text("当前连接使用原有后端。Agent 列表适用于 Codex CLI 模式。").foregroundStyle(.secondary)
                    }
                }.frame(maxWidth: 760, alignment: .leading).padding(.horizontal, 44).padding(.bottom, 28).frame(maxWidth: .infinity)
            }
            if model.connected && model.desktopAgentRoutingAvailable && draft != nil {
                HStack(spacing: 12) {
                    StatusBadge(indicator: saving || loading ? .busy : problem != nil ? .error : saved && !dirty ? .satisfied : dirty ? .listening : .idle,
                                diameter: 34, animated: saving || loading)
                    VStack(alignment: .leading, spacing: 3) {
                        Text(dirty ? "有未保存的修改" : "Agent 设置").font(.system(size: 12, weight: .medium))
                        if let problem {
                            Text(problem).font(.caption).foregroundStyle(.orange).lineLimit(2)
                        } else if saved && !dirty {
                            Text("已保存，新消息立即生效。").font(.caption).foregroundStyle(.secondary)
                        }
                    }
                    Spacer()
                    Button("重新载入") { Task { await reload() } }.buttonStyle(.plain).foregroundStyle(.secondary).disabled(saving || loading)
                    Button(saving ? "正在保存…" : "保存更改") { Task { _ = await save() } }
                        .buttonStyle(GlassButtonStyle(prominent: true))
                        .font(.system(size: 12, weight: .medium))
                        .disabled(saving || loading || !dirty)
                        .accessibilityIdentifier("agent-settings-save")
                }.frame(maxWidth: 760).padding(.horizontal, 44).padding(.vertical, 18).frame(maxWidth: .infinity)
                    .workspaceGlass(in: Rectangle(), material: .regular, bordered: false)
                    .overlay(alignment: .top) { Divider() }
            }
        }.frame(maxWidth: .infinity, maxHeight: .infinity)
        .task(id: model.desktopAgentRoutingAvailable) {
            if model.desktopAgentRoutingAvailable { await reload() }
            else { draft = nil; selectedID = nil; saved = false; problem = nil; navigation.hasUnsavedChanges = false }
        }
        .onChange(of: dirty) { navigation.hasUnsavedChanges = $0 }
        .onChange(of: saving || loading) { navigation.editingBusy = $0 }
        .onDisappear { navigation.editingBusy = false; navigation.hasUnsavedChanges = false }
        .onChange(of: navigation.requested) { destination in
            guard destination != nil else { return }
            if dirty { confirmLeave = true } else { navigation.finishNavigation() }
        }
        .alert("保存 Agent 修改？", isPresented: $confirmLeave) {
            Button("保存并继续") {
                Task {
                    if await save() { navigation.finishNavigation() }
                    else { navigation.cancelNavigation() }
                }
            }
            Button("放弃修改", role: .destructive) { navigation.finishNavigation() }
            Button("继续编辑", role: .cancel) { navigation.cancelNavigation() }
        } message: { Text("当前 Agent 设置的修改尚未保存。") }
    }

    private func settings(_ value: DesktopAgentSettings) -> some View {
        VStack(alignment: .leading, spacing: 20) {
            VStack(alignment: .leading, spacing: 8) {
                let enabled = value.agents.filter(\.enabled)
                HStack {
                    Text("默认回复者")
                    GlassMenuPicker(label: "默认回复者", options: enabled.map(\.id),
                                    selection: Binding(get: { draft?.default_id ?? value.default_id },
                                                       set: { draft?.default_id = $0 })) { id in
                        let name = enabled.first(where: { $0.id == id })?.name ?? ""
                        return name.isEmpty ? "未命名 Agent" : name
                    }.accessibilityIdentifier("default-reply-agent")
                }
                Text("未点名的人工智能专业问题由 Codex 回答。想让其他 Agent 回答，可在本条消息中使用 @标识 或「请用 Agent 名称回复」。")
                    .font(.callout).foregroundStyle(.secondary)
            }.padding(16).frame(maxWidth: .infinity, alignment: .leading)
                .workspaceGlass(in: RoundedRectangle(cornerRadius: 12))

            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Text("可用 Agent").font(.headline)
                    Spacer()
                    Button { addAgent() } label: { Label("添加 Agent", systemImage: "plus") }
                        .disabled(value.agents.count >= 24)
                        .accessibilityIdentifier("add-reply-agent")
                }
                HStack {
                    ForEach(["deepseek-harness", "trae-personal"], id: \.self) { preset in
                        let isDeepSeek = preset == "deepseek-harness"
                        let name = isDeepSeek ? "DeepSeek Harness" : "TRAE 个人版"
                        let alias = isDeepSeek ? "deepseek" : "trae"
                        if !value.agents.contains(where: { $0.id == preset || $0.alias.lowercased() == alias ||
                            $0.name.caseInsensitiveCompare(name) == .orderedSame }) {
                            Button("添加 " + name) {
                                addAgent(DesktopAgentEntry(id: preset, name: name, alias: alias))
                            }.disabled(value.agents.count >= 24)
                        }
                    }
                }
                ForEach(value.agents) { item in
                    Button {
                        selectedID = item.id
                    } label: {
                        HStack(spacing: 10) {
                            Image(systemName: item.kind == "codex" ? "terminal" : "network")
                                .foregroundStyle(.secondary)
                            VStack(alignment: .leading, spacing: 3) {
                                Text(item.name.isEmpty ? "未命名 Agent" : item.name).fontWeight(.medium)
                                Text(item.alias.isEmpty ? "设置点名标识" : "@\(item.alias)")
                                    .font(.caption).foregroundStyle(.secondary)
                            }
                            Spacer()
                            Text(status(item, issues: value.issues)).font(.caption).foregroundStyle(.secondary)
                            Image(systemName: selectedID == item.id ? "chevron.down" : "chevron.right")
                                .font(.caption2).foregroundStyle(.secondary)
                        }.padding(.horizontal, 12).frame(minHeight: 48).contentShape(Rectangle())
                    }.buttonStyle(.plain)
                        .workspaceGlass(in: RoundedRectangle(cornerRadius: 8), highlighted: selectedID == item.id)
                        .accessibilityIdentifier("reply-agent-" + item.alias)
                }
            }

            if let selectedID, let item = value.agents.first(where: { $0.id == selectedID }) {
                editor(item, isDefault: item.id == value.default_id)
            }
        }
    }

    private func editor(_ item: DesktopAgentEntry, isDefault: Bool) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Agent 详情").font(.headline)
            if !dirty, let saved = model.desktopAgents {
                let endpoint = "/desktop-agents/" + item.id + "/identity?revision=" + String(saved.revision)
                SetupIdentityView(endpoint: endpoint) { slot in
                    navigation.setupSlot = slot
                    navigation.select(.setup)
                }.id(endpoint)
            }
            if item.kind == "loop" {
                WeixinPairingView()
            } else {
                Grid(alignment: .leading, horizontalSpacing: 12, verticalSpacing: 10) {
                    GridRow {
                        Text("显示名称")
                        GlassTextField(prompt: "例如 DeepSeek Harness", text: field(item, \.name), label: "显示名称")
                            .accessibilityIdentifier("agent-name")
                    }
                    GridRow {
                        Text("点名标识")
                        GlassTextField(prompt: "例如 deepseek", text: field(item, \.alias), label: "点名标识")
                            .accessibilityIdentifier("agent-alias")
                    }
                    GridRow {
                        Text("擅长的任务")
                        let role = field(item, \.responsibility)
                        GlassTextField(prompt: "例如代码排查、文档检索", text: Binding(
                            get: { role.wrappedValue ?? "" }, set: { role.wrappedValue = $0 }), label: "擅长的任务")
                    }
                    GridRow {
                        Text("连接方式")
                        Text(item.kind == "codex" ? "Codex CLI" : (item.native ?? "").isEmpty ? "兼容 HTTP" : "本机客户端")
                    }
                    if !(item.native ?? "").isEmpty {
                        GridRow {
                            Text("程序配置")
                            Text((item.program ?? "").isEmpty ? "使用本机默认客户端" : (item.program ?? ""))
                        }
                    } else if item.kind == "http" {
                        GridRow {
                            Text("请求地址")
                            GlassTextField(prompt: "https://…/v1/chat/completions", text: field(item, \.url), label: "请求地址")
                                .accessibilityIdentifier("agent-url")
                        }
                        GridRow {
                            Text("模型")
                            GlassTextField(prompt: "服务所用的模型 ID", text: field(item, \.model), label: "模型")
                                .accessibilityIdentifier("agent-model")
                        }
                        GridRow {
                            Text("凭据变量")
                            GlassTextField(prompt: "环境变量名（可选）", text: field(item, \.key_env), label: "凭据变量")
                                .accessibilityIdentifier("agent-key-variable")
                        }
                    } else {
                        GridRow {
                            Text("模型")
                            GlassTextField(prompt: "留空沿用 Codex CLI 设置", text: field(item, \.model), label: "模型")
                                .accessibilityIdentifier("agent-model")
                        }
                    }
                }
                HStack {
                    Toggle("启用此 Agent", isOn: field(item, \.enabled)).toggleStyle(.switch).controlSize(.small).disabled(isDefault)
                    Spacer()
                    Button("移除", role: .destructive) {
                        draft?.agents.removeAll { $0.id == item.id }
                        selectedID = draft?.default_id
                    }.disabled(isDefault)
                }
            }
        }.padding(16).workspaceGlass(in: RoundedRectangle(cornerRadius: 12))
    }

    private func field<T>(_ item: DesktopAgentEntry, _ key: WritableKeyPath<DesktopAgentEntry, T>) -> Binding<T> {
        Binding(get: { draft?.agents.first { $0.id == item.id }?[keyPath: key] ?? item[keyPath: key] },
                set: { newValue in
                    guard let index = draft?.agents.firstIndex(where: { $0.id == item.id }) else { return }
                    draft?.agents[index][keyPath: key] = newValue
                    saved = false
                })
    }

    private func status(_ item: DesktopAgentEntry, issues: [String: String]) -> String {
        if !item.enabled { return "已停用" }
        if model.desktopAgents?.agents.contains(item) != true { return "待保存" }
        return issues[item.id] ?? (item.kind == "codex" ? "CLI 已找到" : "已配置")
    }

    private func addAgent(_ item: DesktopAgentEntry = DesktopAgentEntry()) {
        draft?.agents.append(item)
        selectedID = item.id
        saved = false
    }

    @MainActor private func reload() async {
        loading = true
        defer { loading = false }
        do {
            try await model.loadDesktopAgents()
            draft = model.desktopAgents
            if draft?.agents.contains(where: { $0.id == selectedID }) != true { selectedID = draft?.default_id }
            problem = nil
            saved = false
        } catch { problem = error.localizedDescription }
    }

    @MainActor private func save() async -> Bool {
        guard let draft else { return false }
        saving = true
        defer { saving = false }
        do {
            self.draft = try await model.saveDesktopAgents(draft)
            problem = nil
            saved = true
            return true
        } catch { problem = error.localizedDescription; return false }
    }
}
