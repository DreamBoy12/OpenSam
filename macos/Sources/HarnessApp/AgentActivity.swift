import Foundation
import Combine

struct SidebarAgentStatus {
    let indicator: AgentState
    let label: String

    static func resolve(connected: Bool, connecting: Bool, connectionFailed: Bool,
                        activity: AgentActivity?, unavailable: Bool, recent: AgentState?,
                        sending: Bool, composing: Bool, workItems: [ActiveWorkItem] = []) -> SidebarAgentStatus {
        if connecting { return .init(indicator: .booting, label: "连接中") }
        if !connected { return .init(indicator: connectionFailed ? .error : .dormant, label: connectionFailed ? "连接失败" : "未连接") }
        if unavailable { return .init(indicator: .puzzled, label: "状态待确认") }
        if let work = workItems.first(where: { $0.active }) {
            let status = ConversationWorkStatus.workItem(work)
            return .init(indicator: status.indicator, label: status.label)
        }
        if let execution = activity?.execution, execution.state == "running" {
            let label: String
            switch execution.kind {
            case "summary": label = "正在思考"
            case "search": label = "正在检索"
            case "message": label = "正在回复"
            case "plan": label = "正在规划"
            default: label = "处理中"
            }
            return .init(indicator: .thinking, label: label)
        }
        if sending { return .init(indicator: .thinking, label: "等待处理") }
        if activity == nil { return .init(indicator: .loading, label: "同步状态中") }
        if let recent {
            return .init(indicator: recent, label: recent == .completed ? "任务完成" : recent == .error ? "处理失败" : "任务已停止")
        }
        if let state = activity?.execution?.state, !["completed", "failed", "interrupted"].contains(state) {
            return .init(indicator: .puzzled, label: "状态待确认")
        }
        return .init(indicator: composing ? .listening : .idle, label: composing ? "等待输入" : "待命")
    }
}

/// Row activity is keyed by conversation, independently of the selected chat.
struct ConversationWorkStatus {
    let indicator: AgentState
    let label: String
    let animated: Bool

    static func resolve(conversationID: String, connected: Bool, activity: AgentActivity?,
                        unavailable: Bool, sending: Bool, sendingID: String?, workItems: [ActiveWorkItem] = []) -> Self? {
        guard connected else { return nil }
        let items = workItems.filter { $0.conversation_id == conversationID }
        if let item = items.first(where: { $0.active }) ?? items.first {
            if unavailable { return .init(indicator: .puzzled, label: "任务状态待确认", animated: false) }
            return workItem(item)
        }
        let runningHere = activity?.execution?.conversation_id == conversationID && activity?.execution?.state == "running"
        let waitingHere = sending && sendingID == conversationID
        if unavailable {
            guard runningHere || waitingHere else { return nil }
            return .init(indicator: .puzzled, label: "处理状态待确认", animated: false)
        }
        if runningHere {
            let status = SidebarAgentStatus.resolve(connected: true, connecting: false, connectionFailed: false,
                activity: activity, unavailable: false, recent: nil, sending: false, composing: false)
            return .init(indicator: status.indicator, label: status.label, animated: true)
        }
        if waitingHere { return .init(indicator: .thinking, label: "等待回复", animated: true) }
        return nil
    }

    static func workItem(_ item: ActiveWorkItem) -> Self {
        if item.kind == "engineering" {
            if item.active { return .init(indicator: .thinking, label: EngineeringTask.label(item.status), animated: true) }
            if ["failed", "unknown"].contains(item.delivery_status) {
                return .init(indicator: .puzzled, label: EngineeringTask.deliveryLabel(item.delivery_status), animated: false)
            }
            return .init(indicator: item.status == "succeeded" ? .satisfied : item.status == "cancelled" ? .stopped : .error,
                         label: EngineeringTask.label(item.status), animated: false)
        }
        switch item.status {
        case "accepted": return .init(indicator: .thinking, label: "等待接待", animated: true)
        case "interpreting": return .init(indicator: .thinking, label: "正在接待", animated: true)
        case "awaiting_user": return .init(indicator: .listening, label: "等待你补充", animated: false)
        case "failed": return .init(indicator: .error, label: "接待失败", animated: false)
        case "needs_reconciliation": return .init(indicator: .puzzled, label: "接待状态待核对", animated: false)
        default: return .init(indicator: .satisfied, label: "已回复", animated: false)
        }
    }
}

/// Only observed running → terminal transitions produce a transient result.
@MainActor final class AgentActivityPresentation: ObservableObject {
    @Published private(set) var recent: AgentState?
    private var runningID: String?
    private var expiry: Task<Void, Never>?
    private let resultDuration: UInt64

    init(resultDuration: UInt64 = 2_800_000_000) { self.resultDuration = resultDuration }
    deinit { expiry?.cancel() }

    func observe(_ activity: AgentActivity?) {
        guard let execution = activity?.execution else { reset(); return }
        if execution.state == "running" {
            runningID = execution.id; recent = nil; expiry?.cancel()
            return
        }
        guard runningID == execution.id else { return }
        runningID = nil
        switch execution.state {
        case "completed": recent = .completed
        case "failed": recent = .error
        case "interrupted": recent = .stopped
        default: recent = nil
        }
        expiry?.cancel()
        expiry = Task { [weak self, resultDuration] in
            do { try await Task.sleep(nanoseconds: resultDuration) } catch { return }
            self?.recent = nil
        }
    }

    func reset() { runningID = nil; recent = nil; expiry?.cancel(); expiry = nil }
}
