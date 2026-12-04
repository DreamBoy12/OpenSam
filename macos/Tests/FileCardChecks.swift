import SwiftUI
import Vision

private final class FileCardFixture: URLProtocol {
    static let original = Data("SAM synthetic original".utf8)
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}
    override func startLoading() {
        precondition(request.url?.path == "/conversations/sample/attachments/file" && request.value(forHTTPHeaderField:"X-Desktop-Token") != nil)
        let download = request.url?.query == "mode=original"
        let data = download ? Self.original : Data(#"{"status":"parsed","text":"Verified preview content","note":"Fixture","truncated":false}"#.utf8)
        client?.urlProtocol(self,didReceive:HTTPURLResponse(url:request.url!,statusCode:200,httpVersion:nil,
            headerFields:["Content-Type":download ? "application/octet-stream" : "application/json"])!,cacheStoragePolicy:.notAllowed)
        client?.urlProtocol(self,didLoad:data)
        client?.urlProtocolDidFinishLoading(self)
    }
}

@main struct FileCardChecks {
    @MainActor static func point(_ needle: String, in view: NSView) throws -> NSPoint? {
        view.layoutSubtreeIfNeeded()
        guard let rep = view.bitmapImageRepForCachingDisplay(in:view.bounds) else { return nil }
        view.cacheDisplay(in:view.bounds,to:rep)
        guard let cg = rep.cgImage else { return nil }
        let request = VNRecognizeTextRequest()
        request.recognitionLanguages = ["zh-Hans","en-US"]
        try VNImageRequestHandler(cgImage:cg).perform([request])
        for result in request.results ?? [] {
            guard let text = result.topCandidates(1).first, let range = text.string.range(of:needle),
                  let box = try text.boundingBox(for:range)?.boundingBox else { continue }
            return view.convert(NSPoint(x:box.midX * view.bounds.width,
                y:(view.isFlipped ? 1-box.midY : box.midY) * view.bounds.height),to:nil)
        }
        return nil
    }

    @MainActor static func click(_ label: String, in view: NSView) throws {
        guard let p = try point(label,in:view), let window = view.window else { throw APIError(message:"Missing native control " + label) }
        for type in [NSEvent.EventType.leftMouseDown,.leftMouseUp] {
            let event = NSEvent.mouseEvent(with:type,location:p,modifierFlags:[],timestamp:ProcessInfo.processInfo.systemUptime,
                windowNumber:window.windowNumber,context:nil,eventNumber:1,clickCount:1,pressure:1)!
            window.sendEvent(event)
        }
    }

    @MainActor static func main() async throws {
        let destination = URL(fileURLWithPath:CommandLine.arguments[1])
        _ = NSApplication.shared; NSApp.setActivationPolicy(.accessory); NSApp.finishLaunching()
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [FileCardFixture.self]
        let model = DesktopModel()
        model.connected = true; model.selection = "sample"; model.imageAttachmentsAvailable = true
        model.transport = URLSession(configuration:config); model.imageTransport = model.transport
        let file = ImageAttachment(attachment_id:"file",mime_type:"text/plain",size:FileCardFixture.original.count,
            width:0,height:0,status:"ready",kind:"file",filename:"sample.txt")
        let panels = WorkspacePanels()
        let view = WorkspacePanelHost(panels: panels) {
            MessageFileCard(attachment:file,conversationID:"sample",saveDestination:{ name in
                precondition(name == "sample.txt"); return destination
            }).frame(width: 560)
        }.environmentObject(model).frame(width: 780, height: 580)
        let host = NSHostingView(rootView: view)
        let window = NSWindow(contentRect:NSRect(x:0,y:0,width:780,height:580),styleMask:[.titled],backing:.buffered,defer:false)
        window.contentView = host; window.makeKeyAndOrderFront(nil); window.displayIfNeeded()
        try await Task.sleep(nanoseconds:350_000_000)
        try click("保存原件",in:host)
        for _ in 0..<40 {
            if (try? Data(contentsOf:destination)) == FileCardFixture.original { break }
            try await Task.sleep(nanoseconds:50_000_000)
        }
        guard (try? Data(contentsOf:destination)) == FileCardFixture.original else { throw APIError(message:"Saved bytes differ") }
        try click("查看内容",in:host)
        for _ in 0..<40 {
            try await Task.sleep(nanoseconds:100_000_000)
            if panels.isPresented, try point("Verified preview content", in: host) != nil {
                try click("关闭", in: host)
                try await Task.sleep(for: .milliseconds(100))
                guard !panels.isPresented else { throw APIError(message: "The file preview did not close") }
                try click("查看内容", in: host)
                try await Task.sleep(for: .milliseconds(200))
                guard panels.isPresented else { throw APIError(message: "The file preview did not reopen") }
                let escape = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [],
                    timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: window.windowNumber,
                    context: nil, characters: "\u{1b}", charactersIgnoringModifiers: "\u{1b}", isARepeat: false, keyCode: 53)!
                NSApp.sendEvent(escape)
                try await Task.sleep(for: .milliseconds(100))
                guard !panels.isPresented else { throw APIError(message: "Escape did not close the file preview") }
                print("Native file preview, close and Escape verified; saved original bytes match")
                return
            }
        }
        throw APIError(message:"Native preview was not displayed")
    }
}
