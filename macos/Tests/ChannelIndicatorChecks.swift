import Foundation

@main struct ChannelIndicatorChecks {
    static func main() {
        let online = ChannelHealth(platform: "dingtalk", state: "online", detail: "", changed_at: 1)
        let disabled = ChannelHealth(platform: "feishu", state: "disabled", detail: "", changed_at: 1)
        var bridge = BridgeStatus(running: true, pid: 1, channels: [disabled, online])
        func state(_ platform: String, connected: Bool = true, reliable: Bool = true) -> IMConnectionIndicator {
            IMConnectionIndicator.resolve(platform: platform, connected: connected, reliable: reliable, bridge: bridge)
        }
        precondition(state("dingtalk").online && !state("feishu").online, "Match platforms, never rely on API row order")
        precondition(state("feishu").label == "未启用")
        precondition(!state("dingtalk", connected: false).online, "Disconnected control service overrides cached online")
        precondition(!state("dingtalk", reliable: false).online, "Failed status refresh overrides cached online")
        for value in ["connecting", "failed", "stopped", "disabled", "unknown", "unexpected"] {
            bridge.channels = [ChannelHealth(platform: "feishu", state: value, detail: "", changed_at: 1)]
            precondition(!state("feishu").online && !state("dingtalk").online)
        }
        bridge.channels = nil
        precondition(!state("dingtalk").online && !state("feishu").online)
        bridge = BridgeStatus(running: false, pid: nil, channels: [online])
        precondition(!state("dingtalk").online, "A stopped receiver cannot stay green")
        bridge.external = [ExternalProcess(pid: 2, started: "", mode: "", fingerprint: "")]
        precondition(state("dingtalk").online, "Verified external receiver health is supported")
        bridge.channels = [ChannelHealth(platform: "feishu", state: "online", detail: "", changed_at: 1)]
        precondition(state("feishu").online && !state("dingtalk").online)
        print("IM indicator checks passed: independent platforms, online-only green, disconnected/stale/failed/missing states, external receiver")
    }
}
