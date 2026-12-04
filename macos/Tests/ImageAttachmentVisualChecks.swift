// Compile with the application sources and a temporary HarnessApp.swift copy
// whose @main attribute is removed. No connect(), process, service, or real data.
import SwiftUI
import AppKit

final class ImagePreviewProtocol: URLProtocol {
    static var image = Data()
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        precondition(request.url?.host == "127.0.0.1")
        precondition(request.value(forHTTPHeaderField: "X-Desktop-Token") != nil)
        client?.urlProtocol(self, didReceive: HTTPURLResponse(url: request.url!, statusCode: 200,
            httpVersion: nil, headerFields: ["Content-Type": "image/png"])!, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Self.image)
        client?.urlProtocolDidFinishLoading(self)
    }
    override func stopLoading() {}
}

@main
struct ImageAttachmentVisualChecks {
    @MainActor static func main() async throws {
        _ = NSApplication.shared
        NSApp.setActivationPolicy(.accessory)
        let directory = URL(fileURLWithPath: CommandLine.arguments.dropFirst().first ?? "/tmp/sam-image-previews")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let image = NSImage(size: NSSize(width: 480, height: 300))
        image.lockFocus()
        NSColor(calibratedRed: 0.12, green: 0.32, blue: 0.57, alpha: 1).setFill()
        NSRect(x: 0, y: 0, width: 480, height: 300).fill()
        ("SYNTHETIC IMAGE" as NSString).draw(at: NSPoint(x: 32, y: 220), withAttributes: [.font: NSFont.systemFont(ofSize: 28, weight: .semibold), .foregroundColor: NSColor.white])
        NSColor.systemOrange.setFill(); NSBezierPath(roundedRect: NSRect(x: 32, y: 48, width: 128, height: 128), xRadius: 18, yRadius: 18).fill()
        image.unlockFocus()
        let bytes = NSBitmapImageRep(data: image.tiffRepresentation!)!.representation(using: .png, properties: [:])!
        ImagePreviewProtocol.image = bytes
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [ImagePreviewProtocol.self]
        let model = DesktopModel()
        model.connected = true; model.imageAttachmentsAvailable = true
        model.imageTransport = URLSession(configuration: configuration)
        let conversation = Conversation(id: "synthetic", platform: "desktop", chat_id: "synthetic", title: "图片预览验证", is_direct: 1, session_id: "synthetic", updated_at: 1)
        model.conversations = [conversation]; model.selection = conversation.id
        model.loadedConversation = conversation.id; model.historyLoaded = true
        let ready = ImageAttachment(attachment_id: "ready", mime_type: "image/png", size: bytes.count, width: 480, height: 300, status: "ready")
        let expired = ImageAttachment(attachment_id: "expired", mime_type: "image/png", size: bytes.count, width: 480, height: 300, status: "expired")
        model.messages = [ChatMessage(id: 1, role: "user", sender_id: "synthetic", sender_name: "示例用户", corp_id: "", text: "这张截图里的图形是什么？", files: [], status: "saved", created_at: 1, execution: nil, attachments: [ready, expired]),
                          ChatMessage(id: 2, role: "assistant", sender_id: "assistant", sender_name: "SAM", corp_id: "", text: "第一张是蓝底上的橙色圆角矩形。第二张图片已失效，需要重新上传。", files: [], status: "generated", created_at: 2, execution: nil)]
        var first = try ImageInputLimits.prepare(bytes, filename: "截图.png"); first.state = .uploading(0.45)
        var second = try ImageInputLimits.prepare(bytes, filename: "另一张图片.png"); second.state = .failed("合成的网络失败")
        var third = try ImageInputLimits.prepare(bytes, filename: "参考.png"); third.state = .ready; third.attachment = ready
        model.imageDrafts[conversation.id] = [first, second, third]
        model.drafts[conversation.id] = "请比较这几张图片，指出不同之处。"
        let expressions = EmotionPresentation()
        let theme = ThemeStore(defaults: UserDefaults(suiteName: "sam-ui-preview-" + UUID().uuidString)!)
        let panels = WorkspacePanels()
        let view = WorkspacePanelHost(panels: panels) {
            ChatView(conversation: conversation, identityActive: false)
        }
            .environmentObject(model).environmentObject(expressions).environmentObject(theme)
            .frame(width: 860, height: 820).background(Color(nsColor: .windowBackgroundColor))
        let host = NSHostingView(rootView: view)
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 860, height: 820),
            styleMask: [.titled], backing: .buffered, defer: false)
        window.title = "SAM isolated image UI preview"
        window.contentView = host; window.makeKeyAndOrderFront(nil)
        for (name, appearance) in [("images-light", NSAppearance.Name.aqua), ("images-dark", .darkAqua)] {
            window.appearance = NSAppearance(named: appearance)
            try await Task.sleep(nanoseconds: 450_000_000)
            host.layoutSubtreeIfNeeded(); window.displayIfNeeded()
            let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds)!
            host.cacheDisplay(in: host.bounds, to: bitmap)
            try bitmap.representation(using: .png, properties: [:])!.write(to: directory.appendingPathComponent(name + ".png"))
        }
        let original = NSHostingView(rootView: OriginalImageView(source: .attachment(ready, conversationID: conversation.id), close: {})
            .environmentObject(model).background(Color(nsColor: .windowBackgroundColor)))
        window.contentView = original; window.setContentSize(NSSize(width: 760, height: 560))
        try await Task.sleep(nanoseconds: 450_000_000)
        original.layoutSubtreeIfNeeded(); window.displayIfNeeded()
        let bitmap = original.bitmapImageRepForCachingDisplay(in: original.bounds)!
        original.cacheDisplay(in: original.bounds, to: bitmap)
        try bitmap.representation(using: .png, properties: [:])!.write(to: directory.appendingPathComponent("original-image.png"))
        window.orderOut(nil)
        print("Synthetic image UI snapshots: \(directory.path)")
    }
}
