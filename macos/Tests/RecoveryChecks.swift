// Exercise the real SwiftUI retry button in a task-owned window, using synthetic HTTP responses.
import SwiftUI
import AppKit
import Vision

final class RecoveryFixture: URLProtocol {
    static let lock = NSLock()
    static var retries = 0
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}
    override func startLoading() {
        let path = request.url!.path
        let body: [String:Any]
        Self.lock.lock()
        switch path {
        case "/conversations/example/memory/7/retry":
            precondition(request.httpMethod == "POST")
            Self.retries += 1; body = ["accepted":true]
        case "/conversations/example/memory-status":
            body = ["version":["version":Self.retries], "jobs":[["seq":7, "turn_id":"original-turn",
                "status":Self.retries == 0 ? "failed" : "succeeded", "attempts":2, "error_code":"memory_validation_failed"]]]
        case "/conversations/example/recovery":
            body = ["issues":[], "history":[]]
        default: fatalError("unexpected fixture request")
        }
        Self.lock.unlock()
        client?.urlProtocol(self, didReceive: HTTPURLResponse(url:request.url!,statusCode:200,httpVersion:nil,headerFields:nil)!, cacheStoragePolicy:.notAllowed)
        client?.urlProtocol(self, didLoad: try! JSONSerialization.data(withJSONObject:body))
        client?.urlProtocolDidFinishLoading(self)
    }
}

@main struct RecoveryChecks {
    @MainActor static func retryLocation(_ host: NSView) throws -> NSPoint? {
        guard let rep = host.bitmapImageRepForCachingDisplay(in:host.bounds) else { return nil }
        host.cacheDisplay(in:host.bounds, to:rep)
        guard let image = rep.cgImage else { return nil }
        let request = VNRecognizeTextRequest()
        request.recognitionLanguages = ["zh-Hans","en-US"]
        try VNImageRequestHandler(cgImage:image).perform([request])
        for result in request.results ?? [] {
            guard let text = result.topCandidates(1).first, let range = text.string.range(of:"重试记忆"),
                  let box = try text.boundingBox(for:range)?.boundingBox else { continue }
            let y = host.isFlipped ? 1 - box.midY : box.midY
            return host.convert(NSPoint(x:box.midX * host.bounds.width,y:y * host.bounds.height), to:nil)
        }
        return nil
    }

    @MainActor static func main() async throws {
        _ = NSApplication.shared; NSApp.setActivationPolicy(.accessory)
        NSApp.finishLaunching()
        let model = DesktopModel()
        let configuration = URLSessionConfiguration.ephemeral; configuration.protocolClasses = [RecoveryFixture.self]
        model.transport = URLSession(configuration:configuration)
        model.selection = "example"; model.connected = true; model.memoryRetryAvailable = true
        let host = NSHostingView(rootView: RecoveryView(cid:"example", close: {}).environmentObject(model))
        let window = NSWindow(contentRect:NSRect(x:0,y:0,width:620,height:460),styleMask:[.titled],backing:.buffered,defer:false)
        window.contentView = host; window.orderFront(nil); host.layoutSubtreeIfNeeded(); window.displayIfNeeded()
        defer { window.orderOut(nil); model.transport.invalidateAndCancel() }
        try await Task.sleep(nanoseconds: 600_000_000)
        guard let point = try retryLocation(host) else {
            throw NSError(domain:"RecoveryChecks", code:2, userInfo:[NSLocalizedDescriptionKey:"Retry button not rendered"])
        }
        func buttons(_ view: NSView) -> [NSButton] {
            (view as? NSButton).map { [$0] } ?? view.subviews.flatMap(buttons)
        }
        guard let button = buttons(host).first(where: { $0.bounds.contains($0.convert(point,from:nil)) }) else {
            throw NSError(domain:"RecoveryChecks", code:3, userInfo:[NSLocalizedDescriptionKey:"Native retry control unavailable"])
        }
        button.performClick(nil)
        for _ in 0..<40 {
            try await Task.sleep(nanoseconds:50_000_000)
            if RecoveryFixture.retries == 1, try retryLocation(host) == nil {
                try Data("passed".utf8).write(to:URL(fileURLWithPath:CommandLine.arguments[1]))
                print("SwiftUI memory retry: original item submitted once and cleared after verification")
                return
            }
        }
        throw NSError(domain:"RecoveryChecks", code:1, userInfo:[NSLocalizedDescriptionKey:"SwiftUI retry did not complete"])
    }
}
