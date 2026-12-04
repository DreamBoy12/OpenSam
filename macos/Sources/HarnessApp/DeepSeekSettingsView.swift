import SwiftUI

struct DeepSeekSettingsView: View {
    @EnvironmentObject private var model: DesktopModel
    @EnvironmentObject private var navigation: SettingsNavigation
    @State private var key = ""
    @State private var saving = false
    @State private var refreshing = false
    @State private var saved = false
    @State private var problem: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 20) {
            Text("DeepSeek API").font(.system(size: 28, weight: .medium))
            if !model.connected {
                Text("连接本地控制服务后可配置密钥。").foregroundStyle(.secondary)
                Button("前往连接设置") { navigation.select(.connection) }
            } else if let settings = model.desktopAgents, let sam = settings.agents.first(where: { $0.kind == "loop" }) {
                credentialForm(issue: settings.issues[sam.id])
            } else if model.desktopAgentRoutingAvailable && model.desktopAgents == nil {
                if problem == nil { ProgressView("正在读取凭据状态…").controlSize(.small) }
                else { Button("重新读取") { Task { await refresh() } } }
            } else {
                Text("当前连接未启用 Sam Agent Loop。").foregroundStyle(.secondary)
            }
            if let problem {
                Text(problem).font(.callout).foregroundStyle(.orange).textSelection(.enabled)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .task(id: model.desktopAgentRoutingAvailable) {
            if model.desktopAgentRoutingAvailable { await refresh() }
        }
        .onDisappear { key = "" }
    }

    private func credentialForm(issue: String?) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Sam 的 API Key").font(.headline)
            Text("日常问答、图片理解和长上下文记忆共用这把密钥。保存后由本机 macOS 钥匙串加密保管，页面只显示配置状态。")
                .font(.callout).foregroundStyle(.secondary)
            SecureField(issue == nil ? "输入新密钥以替换现有凭据" : "输入 DeepSeek API Key", text: $key)
                .privacySensitive()
                .textFieldStyle(.roundedBorder)
                .accessibilityLabel("DeepSeek API Key").accessibilityIdentifier("deepseek-api-key")
                .disabled(saving)
                .onChange(of: key) { if !$0.isEmpty { saved = false; problem = nil } }
                .onSubmit { Task { await save() } }
            HStack {
                Button(saving ? "正在保存…" : "保存并检查") { Task { await save() } }
                    .buttonStyle(GlassButtonStyle(prominent: true))
                    .disabled(saving || refreshing || key.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                    .accessibilityIdentifier("save-deepseek-api-key")
                if saved { Text("密钥已保存").font(.callout).foregroundStyle(.secondary) }
                else if issue == nil { Text("凭据已配置").font(.callout).foregroundStyle(.secondary) }
            }
            if let issue {
                Text(issue).font(.callout).foregroundStyle(.secondary)
            } else if let service = model.deepSeekService {
                HStack(alignment: .firstTextBaseline) {
                    Text("模型检查")
                    Text(service.detail.isEmpty ? service.label : service.detail)
                        .foregroundStyle(service.state == "failed" ? Color.orange : .secondary)
                }.font(.callout)
            }
        }
        .padding(16).frame(maxWidth: .infinity, alignment: .leading)
        .workspaceGlass(in: RoundedRectangle(cornerRadius: 12))
    }

    @MainActor private func refresh() async {
        refreshing = true
        defer { refreshing = false }
        do {
            try await model.loadDeepSeekSettings()
            problem = nil
        } catch { problem = error.localizedDescription }
    }

    @MainActor private func save() async {
        let value = key.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !saving, !refreshing, !value.isEmpty, model.connected else { return }
        saving = true
        navigation.editingBusy = true
        defer { saving = false; navigation.editingBusy = false }
        do {
            try await model.saveDeepSeekKey(value)
            key = ""
            saved = true
            await refresh()
        } catch { problem = error.localizedDescription }
    }
}
