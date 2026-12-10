import SwiftUI

/// State belongs to the initiating message. Engineering completion never implies delivery.
struct AgentWorkView: View {
    @EnvironmentObject var model: DesktopModel
    @Environment(\.assistantProfile) private var profile
    let message: ChatMessage
    let conversationID: String
    var detailsOnly = false
    @State private var expandedJobs: Set<String> = []

    private var turn: ReceptionTurn? {
        guard let stored = message.reception, stored.conversation_id == conversationID else { return nil }
        return model.turnsByConversation[conversationID]?[stored.turn_id] ?? stored
    }
    private var jobs: [EngineeringTask] {
        (message.jobs ?? []).filter { $0.conversation_id == conversationID }.map {
            model.tasksByConversation[conversationID]?[$0.job_id] ?? $0
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            if let turn {
                if detailsOnly {
                    HStack {
                        Text("接待 · \(turn.label)").foregroundStyle(.secondary)
                        if model.recoveryAvailable { RecoveryButton(cid: conversationID) }
                    }
                    if jobs.isEmpty { Text("本轮没有额外的公开处理步骤。").foregroundStyle(.secondary) }
                }
                if !detailsOnly { HStack(spacing: 8) {
                    StatusBadge(indicator: turn.active ? .thinking : turn.status == "awaiting_user" ? .listening :
                        ["failed", "needs_reconciliation"].contains(turn.status) ? .puzzled : .satisfied,
                        diameter: 26, animated: turn.active)
                    Text("\(profile.name(or: "SAM")) · \(turn.label)").fontWeight(.medium).lineLimit(1)
                    Spacer()
                }.accessibilityIdentifier("reception-\(turn.turn_id)") }
                if turn.status == "needs_reconciliation" {
                    Text("已保存原消息，等待核对；请勿作为新消息重复提交。").foregroundStyle(.secondary)
                }
                if turn.status == "accepted", model.acceptedTurnRetries[turn.turn_id] != nil {
                    HStack {
                        Text("消息已保存，接待队列繁忙。").foregroundStyle(.secondary)
                        Button("继续排队") { Task { await model.retryAcceptedTurn(turn) } }
                            .buttonStyle(.plain).disabled(model.retryingTurns.contains(turn.turn_id))
                    }
                }
            }
            ForEach(jobs) { job in
                VStack(alignment: .leading, spacing: 10) {
                    HStack(spacing: 8) {
                        if !detailsOnly { StatusBadge(indicator: job.active ? .thinking : job.status == "succeeded" ? .satisfied :
                            job.status == "cancelled" ? .stopped : .puzzled, diameter: 26, animated: job.active) }
                        Text(job.label).fontWeight(.medium)
                        Spacer()
                        if job.can_cancel {
                            Button("取消排队") { Task { await model.cancelTask(job) } }
                                .buttonStyle(.plain).foregroundStyle(.secondary)
                                .disabled(model.cancellingTasks.contains(job.job_id))
                        }
                    }
                    Text(job.job_id).font(.system(size: 10, design: .monospaced)).foregroundStyle(.secondary).textSelection(.enabled)
                    if job.delivery_status != "not_created" {
                        Label(job.deliveryLabel, systemImage: ["failed", "unknown"].contains(job.delivery_status) ? "exclamationmark.circle" : "paperplane")
                            .foregroundStyle(["failed", "unknown"].contains(job.delivery_status) ? Color.orange : Color.secondary)
                    }
                    if job.status == "needs_reconciliation" {
                        Text("可能已经启动，当前不会自动重跑。").foregroundStyle(.secondary)
                    }
                    if job.status != "queued" || !job.progress.isEmpty {
                        if detailsOnly { progress(job) } else {
                        DisclosureGroup("执行进度", isExpanded: Binding(
                            get: { detailsOnly || expandedJobs.contains(job.job_id) },
                            set: { if $0 {
                                expandedJobs.insert(job.job_id)
                                Task { await model.loadTaskDetails(job) }
                            } else { expandedJobs.remove(job.job_id) } })) {
                            progress(job)
                        }
                    }
                    }
                }.accessibilityIdentifier("engineering-\(job.job_id)")
                    .task { if detailsOnly { await model.loadTaskDetails(job) } }
                    .onChange(of: job.updated_at) { _ in
                        if detailsOnly || expandedJobs.contains(job.job_id) { Task { await model.loadTaskDetails(job) } }
                    }
            }
        }.font(.system(size: 12)).padding(detailsOnly ? 0 : 14)
            .workspaceGlass(in: RoundedRectangle(cornerRadius: 10), visible: !detailsOnly)
    }
    private func progress(_ job: EngineeringTask) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            if model.loadingTaskDetails.contains(job.job_id) { ProgressView().controlSize(.small) }
            if let error = model.taskDetailErrors[job.job_id] {
                Text(error).foregroundStyle(.orange)
                Button("重新查询") { Task { await model.loadTaskDetails(job) } }.buttonStyle(.plain)
            }
            if job.progress.isEmpty { Text("暂无公开执行进度。").foregroundStyle(.secondary) }
            ForEach(job.progress) { step in
                VStack(alignment: .leading, spacing: 5) {
                    Text(step.title).fontWeight(.medium)
                    if !step.text.isEmpty { Text(step.text).textSelection(.enabled).foregroundStyle(.secondary) }
                }
            }
            Text("显示公开进度，长输出会截断；工程完成不代表已部署或已送达。").font(.caption2).foregroundStyle(.secondary)
        }.padding(.top, 8)
    }

}
