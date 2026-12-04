import CoreImage
import SwiftUI

private struct WeixinPairStatus: Decodable {
    let state: String
    let qr: String?
}

struct WeixinPairingView: View {
    @EnvironmentObject private var model: DesktopModel
    @State private var qr: NSImage?
    @State private var status = ""
    @State private var pin = ""
    @State private var needsPin = false
    @State private var running = false
    @State private var polling: Task<Void, Never>?

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text("个人微信")
                Spacer()
                Button(qr != nil ? "重新获取二维码" : "绑定微信") {
                    polling?.cancel()
                    polling = Task { await pair() }
                }.disabled(running && qr == nil)
            }
            if let qr {
                Image(nsImage: qr).interpolation(.none).resizable().frame(width: 168, height: 168)
                    .accessibilityLabel("微信绑定二维码")
            }
            if !status.isEmpty { Text(status).font(.caption).foregroundStyle(.secondary) }
            if needsPin {
                HStack {
                    SecureField("手机显示的配对数字", text: $pin).frame(width: 180)
                    Button("确认配对") {
                        needsPin = false
                        polling = Task { await poll(pin) }
                    }.disabled(pin.isEmpty)
                }
            }
        }
        .task {
            if let value: WeixinPairStatus = try? await model.request("/desktop-agents/weixin"), value.state == "paired" {
                status = "已绑定本人微信"
            }
        }
        .onDisappear { polling?.cancel(); polling = nil; pin = ""; qr = nil }
    }

    @MainActor private func pair() async {
        qr = nil; pin = ""; needsPin = false; running = true; status = "正在获取微信二维码…"
        defer { running = false }
        do {
            let result: WeixinPairStatus = try await model.request("/desktop-agents/weixin/pair", method: "POST")
            try Task.checkCancellation()
            let filter = CIFilter(name: "CIQRCodeGenerator")
            filter?.setValue(result.qr?.data(using: .utf8), forKey: "inputMessage")
            guard let image = filter?.outputImage,
                  let cg = CIContext().createCGImage(image, from: image.extent) else {
                status = "二维码生成失败，请重试。"; return
            }
            qr = NSImage(cgImage: cg, size: image.extent.size)
            status = "用本人微信扫码，确认将聊天连接到 CyberSAM。"
            await poll("")
        } catch { if !Task.isCancelled { status = error.localizedDescription } }
    }

    @MainActor private func poll(_ digits: String) async {
        var code = digits
        do {
            while !Task.isCancelled {
                let value: WeixinPairStatus = try await model.request("/desktop-agents/weixin/poll", method: "POST",
                    body: JSONEncoder().encode(["pin": code]), timeout: 12)
                try Task.checkCancellation()
                if value.state == "confirmed" {
                    qr = nil; pin = ""; status = "已绑定本人微信"; return
                }
                if value.state == "pin" {
                    pin = ""; needsPin = true; status = "请输入微信显示的配对数字。"; return
                }
                if value.state == "scanned" { code = "" }
                try await Task.sleep(nanoseconds: 750_000_000)
            }
        } catch {
            if !Task.isCancelled { qr = nil; pin = ""; status = error.localizedDescription }
        }
    }
}
