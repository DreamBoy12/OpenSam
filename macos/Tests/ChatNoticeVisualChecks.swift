import AppKit
import SwiftUI
import Vision

final class ChatNoticeProtocol: URLProtocol {
    static var handler: (URLRequest) -> (Int, Data) = { _ in (200, Data("{}".utf8)) }
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        let (status, data) = Self.handler(request)
        client?.urlProtocol(self, didReceive: HTTPURLResponse(url: request.url!, statusCode: status,
            httpVersion: nil, headerFields: ["Content-Type": "application/json"])!, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: data)
        client?.urlProtocolDidFinishLoading(self)
    }
    override func stopLoading() {}
}

@main
struct ChatNoticeVisualChecks {
    @MainActor static func main() async throws {
        _ = NSApplication.shared
        NSApp.setActivationPolicy(.accessory)
        NSApp.finishLaunching()
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: dir) }
        try await checkChatNotice(in: dir)
    }

    @MainActor static func renderSnapshot<V: View>(_ view: V, size: NSSize, appearance: NSAppearance.Name, to file: URL) async throws {
        let host = NSHostingView(rootView: view.frame(width: size.width, height: size.height))
        let window = NSWindow(contentRect: NSRect(origin: .zero, size: size),
                              styleMask: [.titled, .closable, .fullSizeContentView], backing: .buffered, defer: false)
        window.titlebarAppearsTransparent = true
        window.titleVisibility = .hidden
        window.appearance = NSAppearance(named: appearance)
        window.contentView = host
        window.center()
        window.makeKeyAndOrderFront(nil)
        defer { window.orderOut(nil) }
        try await Task.sleep(for: .milliseconds(750))
        host.layoutSubtreeIfNeeded()
        window.displayIfNeeded()
        try await Task.sleep(for: .milliseconds(150))
        guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else {
            throw APIError(message: "Failed to create bitmap for \(file.lastPathComponent)")
        }
        host.cacheDisplay(in: host.bounds, to: bitmap)
        guard let png = bitmap.representation(using: .png, properties: [:]) else {
            throw APIError(message: "Failed to encode PNG for \(file.lastPathComponent)")
        }
        try png.write(to: file)
    }

    @MainActor static func checkChatNotice(in dir: URL) async throws {
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let model = DesktopModel(isCyberSAM: true)
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [ChatNoticeProtocol.self]
        model.transport = URLSession(configuration: config)
        model.connected = true
        ChatNoticeProtocol.handler = { request in
            switch request.url!.path {
            case "/bridge": return (504, Data(#"{"detail":"Gateway Timeout"}"#.utf8))
            case "/capabilities": return (200, Data(#"{"features":[]}"#.utf8))
            case "/activity": return (200, Data("{}".utf8))
            default: return (200, Data("[]".utf8))
            }
        }
        await model.refresh()
        let suite = "cybersam.chat-notice." + UUID().uuidString
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let theme = ThemeStore(defaults: defaults)
        let root = WorkspaceView().modifier(ThemeRoot()).environmentObject(model)
            .environmentObject(theme).environmentObject(SettingsNavigation()).environmentObject(WorkspacePanels())
        for width in [980, 1380] {
            theme.mode = width == 980 ? .light : .dark
            let file = dir.appendingPathComponent("chat-notice-\(width).png")
            try await renderSnapshot(root, size: NSSize(width: width, height: 720), appearance: width == 980 ? .aqua : .darkAqua, to: file)
            let recognition = VNRecognizeTextRequest()
            recognition.recognitionLanguages = ["zh-Hans", "en-US"]
            try VNImageRequestHandler(url: file).perform([recognition])
            let lines = (recognition.results ?? []).compactMap { $0.topCandidates(1).first?.string }
            let text = lines.joined().filter { !$0.isWhitespace }
            precondition(text.contains("刷新服务状态") && text.contains("自动重试") && text.contains("服务管理"), "Missing Chinese notice at width \(width): \(lines)")
            precondition(!text.contains("Gateway") && !text.contains("cancelled"))
        }
        print("Chinese chat notice rendered at 980 and 1380 points with a cause and recovery instructions")
    }
}
