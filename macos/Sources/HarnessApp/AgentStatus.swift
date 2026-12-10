import SwiftUI

/// Public work-state vocabulary shown next to agents, conversations and jobs.
/// The open-source edition renders it as a static badge: no expressions or animation.
enum AgentState: String, CaseIterable, Identifiable {
    case idle, listening, thinking, receiving, busy, replying, searching, recalling, loading, booting
    case satisfied, completed, error, refused, stopped, puzzled, dormant
    var id: String { rawValue }

    var title: String {
        switch self {
        case .idle: return "空闲"
        case .listening: return "等待输入"
        case .thinking: return "处理中"
        case .receiving: return "已接收"
        case .busy: return "处理中"
        case .replying: return "正在回复"
        case .searching: return "检索中"
        case .recalling: return "读取历史"
        case .loading: return "加载中"
        case .booting: return "连接中"
        case .satisfied: return "已完成"
        case .completed: return "已完成"
        case .error: return "出错"
        case .refused: return "受限"
        case .stopped: return "已停止"
        case .puzzled: return "需要关注"
        case .dormant: return "未连接"
        }
    }

    var symbol: String {
        switch self {
        case .idle, .listening: return "circle"
        case .thinking, .receiving, .busy, .replying, .searching, .recalling, .loading, .booting: return "ellipsis"
        case .satisfied, .completed: return "checkmark"
        case .error: return "exclamationmark"
        case .refused: return "lock"
        case .stopped: return "stop.fill"
        case .puzzled: return "questionmark"
        case .dormant: return "moon.zzz"
        }
    }

    var tint: Color {
        switch self {
        case .idle, .dormant: return .secondary
        case .listening: return .accentColor
        case .thinking, .receiving, .busy, .replying, .searching, .recalling, .loading, .booting: return .blue
        case .satisfied, .completed: return .green
        case .error: return .red
        case .refused, .puzzled: return .orange
        case .stopped: return .gray
        }
    }
}

enum AgentStateResolver {
    static func execution(_ record: ExecutionRecord) -> AgentState {
        switch record.state {
        case "completed": return .satisfied
        case "failed": return .error
        case "interrupted": return .stopped
        case "running": return .thinking
        default: return .puzzled
        }
    }
    static func channel(_ state: String) -> AgentState {
        switch state {
        case "online": return .satisfied
        case "connecting": return .loading
        case "failed": return .error
        case "disabled", "stopped": return .dormant
        default: return .puzzled
        }
    }
    static func current(conversationID: String?, loadedID: String?, messages: [ChatMessage], sending: Bool,
                        sendingID: String?, creating: Bool, blocked: Bool = false, composing: Bool = false,
                        loadingHistory: Bool = false) -> AgentState {
        // Never let the previous conversation's messages drive the newly selected badge.
        if let cid = conversationID, cid == loadedID {
            let jobs = messages.flatMap { $0.jobs ?? [] }.filter { $0.conversation_id == cid }
            let turns = messages.compactMap(\.reception).filter { $0.conversation_id == cid }
            if jobs.contains(where: \.active) || turns.contains(where: \.active) { return .thinking }
            let records = messages.filter { $0.reception == nil }.compactMap(\.execution)
            if let active = records.last(where: \.active) { return execution(active) }
            if sending && sendingID == cid { return .thinking }
            if blocked { return .refused }
            if loadingHistory { return .recalling }
            if composing { return .listening }
            if let last = turns.last {
                if last.status == "awaiting_user" { return .listening }
                if ["failed", "needs_reconciliation"].contains(last.status) { return .puzzled }
                if let job = jobs.last(where: { last.job_ids.contains($0.job_id) }) {
                    if ["failed", "unknown"].contains(job.delivery_status) { return .puzzled }
                    if job.status == "succeeded" { return .satisfied }
                    if job.status == "cancelled" { return .stopped }
                    return .puzzled
                }
                return last.status == "engineering_queued" ? .thinking : .satisfied
            }
            if let last = records.last { return execution(last) }
        }
        if sending && conversationID != nil && sendingID == conversationID { return .thinking }
        if creating && conversationID == nil { return .thinking }
        if loadingHistory && conversationID != nil { return .recalling }
        return blocked ? .refused : composing ? .listening : .idle
    }
}

/// Static status badge. Extra layout parameters are accepted so call sites stay simple.
struct StatusBadge: View {
    var indicator: AgentState = .idle
    var diameter: CGFloat = 32
    var animated = false
    var interactive = false
    var active = true
    var animatesCompactHalo = false
    var listening = false
    var onDoubleTap: (() -> Void)? = nil

    var body: some View {
        ZStack {
            Circle().fill(indicator.tint.opacity(0.14))
            Circle().stroke(indicator.tint.opacity(0.55), lineWidth: max(1, diameter * 0.05))
            Image(systemName: indicator.symbol)
                .font(.system(size: diameter * 0.42, weight: .semibold))
                .foregroundStyle(indicator.tint)
        }
        .frame(width: diameter, height: diameter)
        .contentShape(Circle())
        .onTapGesture(count: 2) { onDoubleTap?() }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(indicator.title)
    }
}

/// Compact mark used beside messages and channels.
struct AgentIdentityMark: View {
    @Environment(\.assistantProfile) private var profile
    var diameter: CGFloat = 20
    var indicator: AgentState = .idle
    var usesProfile = false
    var body: some View {
        Group {
            if usesProfile, profile.avatar != nil {
                AgentIdentity(diameter: diameter, indicator: indicator)
            } else {
                StatusBadge(indicator: indicator, diameter: diameter)
            }
        }.accessibilityHidden(true)
    }
}

/// Static avatar used in the sidebar and welcome screen.
struct AgentIdentity: View {
    @Environment(\.assistantProfile) private var profile
    var diameter: CGFloat = 180
    var indicator: AgentState = .idle
    var active = true
    var listening = false

    var body: some View {
        ZStack(alignment: .bottomTrailing) {
            AssistantPortrait(profile: profile, diameter: diameter)
            StatusBadge(indicator: indicator, diameter: max(10, diameter * 0.26))
                .background(Circle().fill(Palette.paper))
                .allowsHitTesting(false)
        }
        .contentShape(Circle())
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(profile.name(or: "SAM")) · \(indicator.title)")
    }
}
