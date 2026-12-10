import SwiftUI

/// A question has one assistant header, shared by reception, engineering and answers.
struct ChatTurnView: View {
    @EnvironmentObject var model: DesktopModel
    @Environment(\.assistantProfile) private var profile
    let turn: ChatTurnDisplay
    let conversationID: String?
    let commentDocument: FeishuCommentDocument?
    var platformSource: String = "本机"
    @State private var expanded = false

    private var work: ChatMessage? { turn.work }
    private var reception: ReceptionTurn? {
        guard let stored = work?.reception, let cid = conversationID else { return work?.reception }
        return model.turnsByConversation[cid]?[stored.turn_id] ?? stored
    }
    private var jobs: [EngineeringTask] {
        (work?.jobs ?? []).map { job in
            conversationID.flatMap { model.tasksByConversation[$0]?[job.job_id] } ?? job
        }
    }
    private var active: Bool { reception?.active == true || jobs.contains { $0.active } || work?.execution?.active == true }
    private var hasDetails: Bool { reception != nil || !jobs.isEmpty || work?.execution != nil }
    private var usesProfile: Bool { turn.answers.first?.usesAssistantProfile(builtinSenderID: model.builtinSenderID) ?? true }
    private var author: String {
        let name = turn.answers.first?.author ?? "SAM"
        return usesProfile ? profile.name(or: name) : name
    }
    private var status: String {
        if let job = jobs.first(where: { $0.active }) { return job.label }
        if let job = jobs.first(where: { ["failed", "needs_reconciliation"].contains($0.status) }) { return job.label }
        if let job = jobs.last { return job.label }
        return reception?.label ?? work?.execution?.label ?? ""
    }
    private var indicator: AgentState {
        if active { return .thinking }
        if jobs.contains(where: { ["failed", "needs_reconciliation"].contains($0.status) }) || reception?.status == "failed" { return .puzzled }
        if let execution = work?.execution { return AgentStateResolver.execution(execution) }
        if jobs.last?.status == "cancelled" { return .stopped }
        return reception?.status == "awaiting_user" ? .listening : .satisfied
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            if let question = turn.question {
                MessageRow(message: question, conversationID: conversationID,
                           commentDocument: commentDocument, platformSource: platformSource)
            }
            if hasDetails || !turn.answers.isEmpty {
                VStack(alignment: .leading, spacing: 12) {
                    HStack(spacing: 8) {
                        Button { if hasDetails { expanded.toggle() } } label: {
                            HStack(spacing: 8) {
                                AgentIdentityMark(diameter: 28, indicator: indicator, usesProfile: usesProfile)
                                Text(verbatim: author).fontWeight(.semibold).lineLimit(1)
                                if !status.isEmpty { Text(status).foregroundStyle(.secondary) }
                                if let execution = work?.execution {
                                    if execution.active {
                                        TimelineView(.periodic(from: .now, by: 1)) { context in
                                            elapsed(execution, at: context.date)
                                        }
                                    } else {
                                        elapsed(execution, at: .now)
                                    }
                                }
                                if hasDetails {
                                    Image(systemName: expanded ? "chevron.down" : "chevron.right")
                                        .font(.system(size: 9, weight: .semibold)).foregroundStyle(.secondary)
                                }
                            }.contentShape(Rectangle())
                        }.buttonStyle(.plain)
                            .help(hasDetails ? (expanded ? "收起处理过程" : "展开处理过程") : author)
                            .accessibilityLabel(hasDetails ? "\(author) · \(status) · \(expanded ? "收起" : "展开")处理过程" : author)
                            .accessibilityValue(hasDetails ? (expanded ? "已展开" : "已收起") : "")
                            .accessibilityIdentifier("turn-header-\(turn.id)")
                        if let answer = turn.answers.last {
                            Text(Date(timeIntervalSince1970: answer.created_at), style: .time).font(.caption2).foregroundStyle(.tertiary)
                        }
                        Spacer(minLength: 8)
                        if !turn.answers.isEmpty {
                            let combinedReply = turn.answers.map(\.text).filter { !$0.isEmpty }.joined(separator: "\n\n")
                            if !combinedReply.isEmpty {
                                HStack(spacing: 12) {
                                    CopyMessageButton(text: combinedReply)
                                    Button { exportMarkdown(combinedReply) } label: {
                                        Image(systemName: "square.and.arrow.down")
                                    }.buttonStyle(.plain).foregroundStyle(.secondary)
                                        .help("保存本轮 Markdown").accessibilityLabel("保存本轮 Markdown")
                                }
                            }
                        }
                    }.font(.system(size: 12))
                    if expanded, let work, let cid = conversationID {
                        VStack(alignment: .leading, spacing: 10) {
                            if reception != nil || !jobs.isEmpty {
                                AgentWorkView(message: work, conversationID: cid, detailsOnly: true)
                            } else if let execution = work.execution {
                                ExecutionView(execution: execution, conversationID: cid, detailsOnly: true)
                            }
                        }.padding(.leading, 36)
                    }
                    ForEach(turn.answers) { answer in
                        MessageRow(message: answer, conversationID: conversationID, showsHeader: false).id(answer.id)
                    }
                }
            }
        }
    }

    private func elapsed(_ execution: ExecutionRecord, at date: Date) -> some View {
        Text(execution.elapsed(at: date)).monospacedDigit().foregroundStyle(.tertiary)
    }
}
