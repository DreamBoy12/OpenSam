import SwiftUI

private struct LoginIdentity: Decodable {
    let kind, display, message: String
    var account: String? = nil
    var tone: String? = nil
    var slot: String?
    var model: String?
    var reception: String?
    var label: String {
        switch kind {
        case "api_key": return "API Key"
        case "account": return "登录账号"
        default: return "登录信息"
        }
    }
}

struct SetupIdentityView: View {
    @EnvironmentObject private var model: DesktopModel
    let endpoint: String
    var showConfiguration: ((String) -> Void)? = nil
    @State private var value: LoginIdentity?
    @State private var retry = 0

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .firstTextBaseline, spacing: 10) {
                Text(value?.label ?? "登录信息").font(.callout).foregroundStyle(.secondary)
                if let value {
                    if value.display.isEmpty {
                        Text(value.message).foregroundStyle(value.tone == "failure" ? Color.red : .secondary).font(.callout)
                    } else {
                        Text(verbatim: value.display).font(value.kind == "api_key" ? .system(.body, design: .monospaced) : .body)
                            .textSelection(.enabled).privacySensitive().foregroundStyle(Color.primary)
                    }
                } else {
                    ProgressView().controlSize(.small).accessibilityLabel("正在读取登录信息")
                }
                Spacer(minLength: 4)
                Button("刷新") { retry += 1 }
                    .font(.callout).disabled(value == nil).accessibilityLabel("刷新登录信息")
            }
            if let open = showConfiguration, let slot = value?.slot, !slot.isEmpty {
                if let reception = value?.reception, !reception.isEmpty { Text("接待模型 · " + reception) }
                if let model = value?.model, !model.isEmpty { Text((slot == "sam" ? "推理模型 · " : "模型 · ") + model) }
                Button("配置此组件") { open(slot) }
            }
            if let account = value?.account {
                HStack(spacing: 10) {
                    Text("客户端登录账号").font(.callout).foregroundStyle(.secondary)
                    Text(verbatim: account).textSelection(.enabled).privacySensitive().foregroundStyle(Color.primary)
                }
            }
        }
        .accessibilityIdentifier("setup-login-identity")
        .task(id: retry) {
            value = nil
            while !Task.isCancelled {
                do {
                    let result: LoginIdentity = try await model.request(endpoint, timeout: 20)
                    try Task.checkCancellation()
                    value = result
                } catch {
                    guard !Task.isCancelled else { return }
                    value = LoginIdentity(kind: "unknown", display: "",
                                          message: "暂时无法读取登录信息。请确认本地服务和客户端可用，然后刷新。", tone: "failure")
                }
                do { try await Task.sleep(nanoseconds: 30_000_000_000) }
                catch { return }
            }
        }
    }
}
