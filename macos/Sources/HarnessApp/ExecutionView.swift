import SwiftUI

/// A persistent account of public backend activity, attached to its initiating message.
struct ExecutionView: View {
    @Environment(\.assistantProfile) private var profile
    @EnvironmentObject var model: DesktopModel
    let execution: ExecutionRecord
    let conversationID: String
    var detailsOnly = false
    @State private var expanded: Bool?
    @State private var earlier: [ExecutionStep] = []
    @State private var hasEarlier: Bool?
    @State private var loading = false
    @State private var error: String?

    private var steps: [ExecutionStep] {
        var byID = Dictionary(uniqueKeysWithValues: earlier.map { ($0.id, $0) })
        execution.steps.forEach { byID[$0.id] = $0 }
        return byID.values.sorted { $0.id < $1.id }
    }
    private var isExpanded: Binding<Bool> {
        Binding(get: { expanded ?? execution.active }, set: { expanded = $0 })
    }

    var body: some View {
        if detailsOnly { details } else {
            DisclosureGroup(isExpanded: isExpanded) {
                details
            } label: {
                HStack(spacing: 8) {
                    StatusBadge(indicator: AgentStateResolver.execution(execution), diameter: 30)
                    Text("\(profile.name(or: "SAM")) · \(execution.label)").fontWeight(.medium).lineLimit(1)
                        .accessibilityLabel("\(profile.name(or: "SAM")) · \(execution.label) · \(AgentStateResolver.execution(execution).title)")
                    Spacer()
                    if execution.active {
                        TimelineView(.periodic(from: .now, by: 1)) { context in
                            Text(execution.elapsed(at: context.date)).monospacedDigit().foregroundStyle(.secondary)
                        }
                    } else {
                        Text(execution.elapsed(at: .now)).monospacedDigit().foregroundStyle(.secondary)
                    }
                }.font(.system(size: 12))
            }
            .padding(14).workspaceGlass(in: RoundedRectangle(cornerRadius: 10))
            .accessibilityIdentifier("execution-\(execution.id)")
        }
    }

    private var details: some View {
        VStack(alignment: .leading, spacing: 16) {
            if hasEarlier ?? execution.has_older_steps {
                Button(loading ? "正在加载…" : "加载更早的步骤") { loadEarlier() }
                    .buttonStyle(.plain).foregroundStyle(.secondary).disabled(loading)
            }
            if let error { Text(error).foregroundStyle(.orange) }
            ForEach(steps) { step in
                HStack(alignment: .top, spacing: 10) {
                    stepIndicator(step).frame(width: 14).padding(.top, 2)
                    VStack(alignment: .leading, spacing: 6) {
                        HStack(alignment: .firstTextBaseline) {
                            Text(step.title).fontWeight(.medium)
                            Spacer(minLength: 8)
                            Text(stepStatus(step.status)).font(.caption2).foregroundStyle(.secondary)
                        }
                        if !step.text.isEmpty {
                            Text(step.text)
                                .font(step.kind == "command" ? .system(size: 11, design: .monospaced) : .system(size: 12))
                                .lineSpacing(4).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                        }
                    }
                }
            }
            if execution.state == "interrupted" {
                Text("处理进程已退出。已保留收到的步骤；请确认结果后再决定是否重新发送。")
                    .foregroundStyle(.secondary)
            }
            Text("显示 Codex 公开摘要与执行进度；敏感内容已隐藏，长输出会截断。完成状态不代表 IM 已送达。")
                .font(.caption2).foregroundStyle(.secondary)
        }.font(.system(size: 12)).padding(.top, 14).padding(.leading, 4)
    }

    @ViewBuilder private func stepIndicator(_ step: ExecutionStep) -> some View {
        if step.status == "running" { ProgressView().controlSize(.mini) }
        else {
            Image(systemName: step.status == "completed" ? "checkmark" : step.status == "failed" ? "exclamationmark.circle" : "minus.circle")
                .font(.system(size: 10)).foregroundStyle(step.status == "failed" ? Color.orange : Color.secondary)
        }
    }
    private func stepStatus(_ state: String) -> String {
        switch state {
        case "running": return "进行中"
        case "completed": return "已完成"
        case "failed": return "失败"
        default: return "未确认完成"
        }
    }
    private func loadEarlier() {
        guard !loading, let before = steps.first?.id else { return }
        loading = true; error = nil
        Task {
            defer { loading = false }
            do {
                let page: ExecutionPage = try await model.request("/conversations/\(conversationID)/executions/\(execution.id)/steps?before=\(before)")
                let existing = Set(earlier.map(\.id))
                earlier += page.steps.filter { !existing.contains($0.id) }
                hasEarlier = page.has_older_steps
            } catch { self.error = "步骤加载失败，可点击上方按钮重试。" }
        }
    }
}
