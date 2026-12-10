import AppKit
import Combine
import SwiftUI
import Vision

final class PolishMockProtocol: URLProtocol {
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
struct UIPolishChecks {
    @MainActor static func main() async throws {
        _ = NSApplication.shared
        NSApp.setActivationPolicy(.accessory)
        NSApp.finishLaunching()

        if CommandLine.arguments.dropFirst().first == "--deepseek-settings" {
            try await testDeepSeekKeySettings()
            return
        }
        if CommandLine.arguments.count == 3 && CommandLine.arguments[1] == "--external-services" {
            try await renderListeners(to: URL(fileURLWithPath: CommandLine.arguments[2], isDirectory: true))
            return
        }
        if CommandLine.arguments.count == 3 && CommandLine.arguments[1] == "--chat-notice" {
            try await checkChatNotice(in: URL(fileURLWithPath: CommandLine.arguments[2], isDirectory: true))
            return
        }
        testMarkdownParsing()
        testComposerMentionLogic()
        try await testDeepSeekKeySettings()
        try await testPollingDiffingAvoidsRedundantRedraws()
        try await testSidebarSambotDoubleClickOpensNewChat()
        try await testComposerMentionInteractiveFlow()

        if CommandLine.arguments.count > 1 {
            let outDir = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
            try FileManager.default.createDirectory(at: outDir, withIntermediateDirectories: true)
            try await renderNativePreviews(to: outDir)
        }
        print("UI polish checks passed: Markdown blocks, composer @ mention picker, polling Equatable diffing, sidebar Sambot double-click" +
              (CommandLine.arguments.count > 1 ? ", and native window previews" : ""))
    }

    @MainActor static func testDeepSeekKeySettings() async throws {
        let model = DesktopModel(isCyberSAM: true)
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [PolishMockProtocol.self]
        model.transport = URLSession(configuration: configuration)
        model.connected = true
        model.desktopAgentRoutingAvailable = true
        let lock = NSLock()
        var stored = false
        PolishMockProtocol.handler = { request in
            lock.withLock {
                let result: [String: Any]
                switch (request.httpMethod, request.url!.path) {
                case ("PUT", "/desktop-agents/deepseek-key"):
                    precondition(request.value(forHTTPHeaderField: "Cache-Control") == "no-store")
                    stored = true
                    result = ["saved": true]
                case ("GET", "/desktop-agents"):
                    let agent: [String: Any] = ["id": "sam-loop", "name": "Sam", "kind": "loop", "alias": "sam",
                                                 "enabled": true, "url": "", "model": "", "key_env": ""]
                    result = ["revision": 1, "default_id": "sam-loop", "agents": [agent],
                              "issues": stored ? [:] : ["sam-loop": "尚未配置密钥"]]
                case ("GET", "/bridge"):
                    result = ["running": true, "services": [["id": "loop", "name": "SAM · DeepSeek",
                              "state": stored ? "ready" : "failed", "detail": stored ? "模型检查通过" : "需配置密钥"]]]
                default: return (404, Data())
                }
                return (200, try! JSONSerialization.data(withJSONObject: result))
            }
        }
        defer { model.transport.invalidateAndCancel() }
        try await model.loadDeepSeekSettings()
        let navigation = SettingsNavigation()
        navigation.select(.deepSeek)
        let root = SettingsWorkspace().environmentObject(navigation).environmentObject(model)
            .environmentObject(WorkspacePanels()).environmentObject(ThemeStore()).frame(width: 1000, height: 680)
        let host = NSHostingView(rootView: root)
        let window = NSWindow(contentRect: NSRect(x: -1200, y: 0, width: 1000, height: 680),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.contentView = host
        window.orderBack(nil)
        defer { window.orderOut(nil) }
        func secureField(_ view: NSView) -> NSSecureTextField? {
            if let field = view as? NSSecureTextField { return field }
            return view.subviews.lazy.compactMap { secureField($0) }.first
        }
        try await Task.sleep(for: .milliseconds(500))
        host.layoutSubtreeIfNeeded()
        guard let field = secureField(host), field.stringValue.isEmpty, window.makeFirstResponder(field),
              let editor = field.currentEditor() as? NSTextView else { throw APIError(message: "Missing empty secure field") }
        let fixture = "synthetic-ui-credential"
        editor.insertText(fixture, replacementRange: editor.selectedRange())
        try await Task.sleep(for: .milliseconds(200))
        host.layoutSubtreeIfNeeded()
        guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { throw APIError(message: "Missing settings bitmap") }
        host.cacheDisplay(in: host.bounds, to: bitmap)
        let ocr = VNRecognizeTextRequest()
        ocr.recognitionLanguages = ["zh-Hans", "en-US"]
        try VNImageRequestHandler(cgImage: bitmap.cgImage!).perform([ocr])
        let rows = ocr.results ?? []
        precondition(!rows.contains { $0.topCandidates(1).first?.string.contains(fixture) == true }, "Credential rendered visibly")
        guard let button = rows.first(where: {
            let title = $0.topCandidates(1).first?.string ?? ""
            return title.count <= 10 && title.contains("保存") && title.contains("检查")
        }) else { throw APIError(message: "Missing save button") }
        let point = NSPoint(x: button.boundingBox.midX * host.bounds.width, y: button.boundingBox.midY * host.bounds.height)
        for type in [NSEvent.EventType.leftMouseDown, .leftMouseUp] {
            if let event = NSEvent.mouseEvent(with: type, location: point, modifierFlags: [], timestamp: ProcessInfo.processInfo.systemUptime,
                                              windowNumber: window.windowNumber, context: nil, eventNumber: 1, clickCount: 1, pressure: 1) {
                window.sendEvent(event)
            }
        }
        for _ in 0..<50 {
            if model.deepSeekService?.state == "ready" && field.stringValue.isEmpty { break }
            try await Task.sleep(for: .milliseconds(40))
        }
        precondition(lock.withLock { stored } && field.stringValue.isEmpty && model.deepSeekService?.state == "ready")
        print("DeepSeek settings passed: masked input, save click, cleared field and model status")
    }

    static func testMarkdownParsing() {
        let sample = """
        # 标题

        一段普通说明，含 `inline_code` 与 \\(E=mc^2\\)。

        > [!NOTE]
        > 提示框支持 **加粗** 与公式 $x_1 + x_n = X$。

        > 普通引用摘要。

        ---

        - [x] 已完成任务
        - [ ] 待办任务
        - 第一项检查
          - 嵌套子项
        1. 有序步骤一

        $$
        \\sum_{i=1}^{n} x_i = X
        $$

        ```swift
        let appearance = "glass"
        ```

        | 页面 | 样式 | 备注 |
        | :--- | :---: | ---: |
        | 聊天 | 半透明 | 含 \\| 转义 |
        """
        let blocks = MarkdownBody.parseBlocks(sample)
        let kinds = blocks.map(\.kind)
        precondition(kinds == ["heading", "body", "callout", "quote", "divider", "list", "math", "code", "table"],
                     "Unexpected markdown block kinds: \(kinds)")
        precondition(blocks[2].meta == "NOTE", "Callout kind must be parsed")
        precondition(blocks[6].text.contains("\\sum_{i=1}^{n}"), "Display math block must preserve raw LaTeX")
        precondition(blocks[7].language == "swift", "Code fence language must be preserved")
        let rowCells = MarkdownBody.splitTableRow("| 聊天 | 半透明 | 含 \\| 转义 |")
        precondition(rowCells == ["聊天", "半透明", "含 | 转义"], "Escaped pipe in table cell failed: \(rowCells)")
        precondition(MarkdownBody.isTableSeparator("| --- | :---: | ---: |"))
        precondition(!MarkdownBody.isTableSeparator("| 聊天 | 半透明 |"))
        precondition(MarkdownBody.parseTableAlignments("| :--- | :---: | ---: |") == [.leading, .center, .trailing])

        // Inline math & literal dollar boundary tests (including the user's exact Feishu formula case).
        let tokens1 = RichInlineTokenizer.tokenize(#"示例 \(E=mc^2\) 与 \(\sum_{i=1}^{n}x_i=X\)，以及 `\(code\)`"#)
        precondition(tokens1 == [
            .markdown("示例 "), .math("E=mc^2"), .markdown(" 与 "), .math(#"\sum_{i=1}^{n}x_i=X"#),
            .markdown("，以及 "), .code(#"\(code\)"#)
        ], "Inline math tokenization mismatch: \(tokens1)")

        let literalDollars = RichInlineTokenizer.tokenize("$ 或 $$ 是公式标记；预算约 $100 到 $200。")
        precondition(literalDollars == [.markdown("$ 或 $$ 是公式标记；预算约 $100 到 $200。")],
                     "Literal dollars must not trigger math: \(literalDollars)")

        // Verify bold wrapping inline code & multi-code bullet lines keep Markdown intact.
        let boldCode = RichTextView.extractInlineMath("因此**目前不能读取任何 `codespace` 项目代码**。")
        precondition(boldCode.formulas.isEmpty && boldCode.markdown == "因此**目前不能读取任何 `codespace` 项目代码**。",
                     "Backtick code inside bold must remain intact for Markdown parser")
        let parsedBoldCode = try? AttributedString(markdown: boldCode.markdown, options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace))
        precondition(parsedBoldCode != nil && !String(parsedBoldCode!.characters).contains("**"),
                     "Bold delimiters around inline code must be parsed, never printed literally")

        // TeX AST flat vs 2D classification.
        precondition(TeXParser.isFlatInline(TeXParser.parse("E=mc^2")), "E=mc^2 should render as flat selectable text")
        precondition(TeXParser.isFlatInline(TeXParser.parse("x_1")), "x_1 should render as flat selectable text")
        precondition(!TeXParser.isFlatInline(TeXParser.parse(#"\sum_{i=1}^{n}x_i=X"#)), "Big sum must use 2D math layout")
        precondition(!TeXParser.isFlatInline(TeXParser.parse(#"\frac{-b \pm \sqrt{b^2-4ac}}{2a}"#)), "Fraction+sqrt must use 2D math layout")
    }

    @MainActor static func testPollingDiffingAvoidsRedundantRedraws() async throws {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [PolishMockProtocol.self]
        let model = DesktopModel(isCyberSAM: true)
        model.transport = URLSession(configuration: config)
        model.connected = true
        model.multipleActivitiesAvailable = true

        PolishMockProtocol.handler = { req in
            switch req.url!.path {
            case "/capabilities":
                return (200, Data(#"{"features":["multiple_activities"]}"#.utf8))
            case "/conversations":
                return (200, Data(#"[{"id":"c1","platform":"desktop","chat_id":"c1","title":"测试会话","is_direct":1,"session_id":"s1","updated_at":100}]"#.utf8))
            case "/activity":
                return (200, Data(#"{"execution":null}"#.utf8))
            case "/activities":
                return (200, Data(#"{"items":[],"has_more":false}"#.utf8))
            case "/bridge":
                return (200, Data(#"{"running":true,"pid":123,"channels":[{"platform":"feishu","state":"online","detail":"ok","changed_at":10}]}"#.utf8))
            default:
                return (200, Data("{}".utf8))
            }
        }

        // First refresh populates initial state.
        await model.refresh()
        precondition(model.conversations.count == 1 && model.bridge.running)

        var changes = 0
        let token = model.objectWillChange.sink { _ in changes += 1 }
        defer { token.cancel() }

        // Second identical refresh must not trigger any @Published objectWillChange.
        await model.refresh()
        precondition(changes == 0, "Identical poll triggered \(changes) unnecessary SwiftUI redraws")

        // Changing bridge state must still emit objectWillChange.
        PolishMockProtocol.handler = { req in
            switch req.url!.path {
            case "/conversations":
                return (200, Data(#"[{"id":"c1","platform":"desktop","chat_id":"c1","title":"测试会话","is_direct":1,"session_id":"s1","updated_at":100}]"#.utf8))
            case "/activity":
                return (200, Data(#"{"execution":null}"#.utf8))
            case "/activities":
                return (200, Data(#"{"items":[],"has_more":false}"#.utf8))
            case "/bridge":
                return (200, Data(#"{"running":false,"pid":null,"channels":[{"platform":"feishu","state":"stopped","detail":"off","changed_at":20}]}"#.utf8))
            default:
                return (200, Data("{}".utf8))
            }
        }
        await model.refresh()
        precondition(changes > 0 && !model.bridge.running, "Real state change must trigger update")
    }

    @MainActor static func findIdentityWebViews(in view: NSView) -> [IdentityWebView] {
        var found: [IdentityWebView] = []
        if let web = view as? IdentityWebView { found.append(web) }
        for sub in view.subviews { found.append(contentsOf: findIdentityWebViews(in: sub)) }
        return found
    }

    @MainActor static func testSidebarSambotDoubleClickOpensNewChat() async throws {
        let model = sampleModel()
        let theme = ThemeStore(); theme.mode = .light; theme.accent = .neutral
        let nav = SettingsNavigation()
        let panels = WorkspacePanels()
        let size = NSSize(width: 1180, height: 800)
        let root = WorkspaceView()
            .modifier(ThemeRoot())
            .environmentObject(model)
            .environmentObject(theme)
            .environmentObject(nav)
            .environmentObject(panels)
            .frame(width: size.width, height: size.height)
        let host = NSHostingView(rootView: root)
        let window = NSWindow(contentRect: NSRect(origin: .zero, size: size),
                              styleMask: [.titled, .closable, .fullSizeContentView], backing: .buffered, defer: false)
        window.titlebarAppearsTransparent = true
        window.titleVisibility = .hidden
        window.appearance = NSAppearance(named: .aqua)
        window.contentView = host
        window.center()
        window.makeKeyAndOrderFront(nil)
        defer { window.orderOut(nil) }
        try await Task.sleep(for: .milliseconds(500))
        host.layoutSubtreeIfNeeded()
        window.displayIfNeeded()

        // Sidebar must no longer contain the "新对话" button (left region x < 0.25).
        guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds),
              let cgImage = bitmap.cgImage else {
            throw APIError(message: "Failed to capture sidebar bitmap for new-chat removal check")
        }
        host.cacheDisplay(in: host.bounds, to: bitmap)
        guard let rendered = bitmap.cgImage else {
            throw APIError(message: "Missing rendered cgImage")
        }
        let ocr = VNRecognizeTextRequest()
        ocr.recognitionLanguages = ["zh-Hans", "en-US"]
        try VNImageRequestHandler(cgImage: rendered).perform([ocr])
        let sidebarNewChatHit = ocr.results?.first { result in
            result.boundingBox.midX < 0.25 && (result.topCandidates(1).first?.string.contains("新对话") == true)
        }
        precondition(sidebarNewChatHit == nil, "Sidebar must not render the removed '新对话' button")
        _ = cgImage

        // Locate the top-left sidebar IdentityWebView (smallest midX).
        let orbs = findIdentityWebViews(in: host)
        guard let sidebarOrb = orbs.min(by: { $0.convert($0.bounds, to: nil).midX < $1.convert($1.bounds, to: nil).midX }) else {
            throw APIError(message: "Could not locate sidebar Sambot IdentityWebView")
        }
        let centerInWindow = sidebarOrb.convert(NSPoint(x: sidebarOrb.bounds.midX, y: sidebarOrb.bounds.midY), to: nil)
        precondition(sidebarOrb.isMonitoringClicks, "Sidebar Sambot IdentityWebView must register local click monitor")
        precondition(sidebarOrb.receivesHit(at: centerInWindow), "Sidebar Sambot orb must receive hits when unobstructed")

        func dispatchOrbClick(count: Int) async throws {
            for type in [NSEvent.EventType.leftMouseDown, .leftMouseUp] {
                let event = NSEvent.mouseEvent(with: type, location: centerInWindow, modifierFlags: [],
                    timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: window.windowNumber,
                    context: nil, eventNumber: count, clickCount: count, pressure: 1)!
                sidebarOrb.handleMouseEvent(event)
            }
            try await Task.sleep(for: .milliseconds(80))
        }

        // 1. Single-click on Sambot keeps existing selection.
        precondition(model.selection == "c1")
        try await dispatchOrbClick(count: 1)
        precondition(model.selection == "c1", "Single-click on Sambot must not leave current conversation")

        // 2. Double-click on Sambot opens a new conversation (selection == nil).
        try await dispatchOrbClick(count: 2)
        precondition(model.selection == nil, "Double-click on sidebar Sambot must open a new conversation")

        func flushUI() {
            RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.05))
            host.layoutSubtreeIfNeeded()
            window.displayIfNeeded()
            RunLoop.main.run(mode: .default, before: Date(timeIntervalSinceNow: 0.05))
        }

        // 3. Double-click must be ignored when a modal panel is presented.
        model.selection = "c1"
        flushUI()
        panels.present(dismissOnOutsideTap: false) { close in
            ConversationDetailsView(embedded: false, close: close)
        }
        flushUI()
        precondition(sidebarOrb.onDoubleTap == nil, "Modal panel must disable sidebar Sambot double-click handler")
        try await dispatchOrbClick(count: 2)
        precondition(model.selection == "c1", "Double-click while modal panel is presented must not open new chat")
        panels.dismiss()
        flushUI()
        precondition(sidebarOrb.onDoubleTap != nil, "Dismissing modal panel must restore sidebar Sambot double-click")

        // 4. Double-click must be ignored when settings workspace is open.
        nav.open()
        flushUI()
        precondition(sidebarOrb.onDoubleTap == nil, "Settings overlay must disable sidebar Sambot double-click handler")
        try await dispatchOrbClick(count: 2)
        precondition(model.selection == "c1", "Double-click while settings is open must not open new chat")
        print("Sidebar Sambot double-click checks passed (removed button OCR, single-click, double-click, modal & settings guards)")
    }

    @MainActor static func sampleModel() -> DesktopModel {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [PolishMockProtocol.self]
        let now = Date().timeIntervalSince1970
        let c1 = Conversation(id: "c1", platform: "feishu", chat_id: "oc_12345", title: "界面验收 · 飞书续聊", is_direct: 0, session_id: "sess_88a1c3f2", updated_at: now - 120)
        let c2 = Conversation(id: "c2", platform: "feishu", chat_id: "oc_example", title: "项目群", is_direct: 0, session_id: "sess_feishu_1", updated_at: now - 300)
        let c3 = Conversation(id: "c3", platform: "desktop", chat_id: "local-1", title: "本机 · SAM 架构梳理", is_direct: 1, session_id: "sess_local_1", updated_at: now - 900)
        let convData = (try? JSONEncoder().encode([c1, c2, c3])) ?? Data("[]".utf8)
        let messages: [ChatMessage] = [
            ChatMessage(id: 1, role: "user", sender_id: "ou_feishu_user", sender_name: "飞书同事", corp_id: "",
                        text: "麻烦先核对一下新版的表格排版、深浅主题预览和弹窗防透穿效果。",
                        files: [], status: "saved", created_at: now - 240, execution: nil, message_key: "m0"),
            ChatMessage(id: 2, role: "user", sender_id: "local-owner", sender_name: "我", corp_id: "",
                        text: "请回顾这次联调的验收结果，列出关键记录与测试结论，方便下次继续核对。",
                        files: [], status: "saved", created_at: now - 180, execution: nil, message_key: "m1"),
            ChatMessage(id: 3, role: "assistant", sender_id: "assistant", sender_name: "SAM", corp_id: "",
                        text: """
                        # 联调验收摘要

                        > 所有 P0 界面缺陷与后台轮询优化已完成原生核验。

                        - **对比度升级**：正文使用高对比中性色，保留左侧色条与来源胶囊。
                        - **Markdown 排版**：支持代码语言标签、复制反馈、列表与紧凑表格。

                        ```swift
                        let appearance = "glass"
                        ```

                        | 页面 | 样式 | 状态 |
                        | --- | --- | --- |
                        | 聊天 | 半透明玻璃 | 已验证 |
                        | 弹窗 | 柔焦防透穿 | 已验证 |
                        """,
                        files: [], status: "generated", created_at: now - 170, execution: nil,
                        attachments: [ImageAttachment(attachment_id: "a1", mime_type: "application/octet-stream", size: 640, width: 0, height: 0, status: "ready", kind: "file", filename: "示例记录.txt")],
                        message_key: "m1:reply")
        ]
        let msgData = (try? JSONEncoder().encode(messages)) ?? Data("[]".utf8)
        let bridgeData = (try? JSONEncoder().encode(BridgeStatus(running: true, pid: 100, channels: [
            ChannelHealth(platform: "feishu", state: "online", detail: "已连接飞书机器人", changed_at: now - 60)
        ]))) ?? Data("{}".utf8)
        let agents = DesktopAgentSettings(
            revision: 1,
            default_id: "codex",
            agents: [
                DesktopAgentEntry(id: "codex", name: "Codex", alias: "codex", kind: "codex", enabled: true),
                DesktopAgentEntry(id: "deepseek", name: "DeepSeek", alias: "ds", kind: "http", enabled: true, url: "https://example.test/v1", model: "deepseek-r1")
            ]
        )
        let agentsData = (try? JSONEncoder().encode(agents)) ?? Data("{}".utf8)
        let policyData = (try? JSONEncoder().encode(Policy(group_mode: "allowlist", direct_mode: "allowlist",
            groups: [Entry(id: "oc_12345", name: "产品研发群")], users: [Entry(id: "ou_owner", name: "我")]))) ?? Data("{}".utf8)

        PolishMockProtocol.handler = { req in
            switch req.url!.path {
            case "/capabilities":
                return (200, Data(#"{"features":["image_attachments","desktop_agent_routing","operator_recovery","attachment_archives"]}"#.utf8))
            case "/conversations": return (200, convData)
            case "/activity": return (200, Data(#"{"execution":null}"#.utf8))
            case "/activities": return (200, Data(#"{"items":[],"has_more":false}"#.utf8))
            case "/bridge": return (200, bridgeData)
            case "/desktop-agents": return (200, agentsData)
            case "/permissions/feishu": return (200, policyData)
            case "/directory/feishu/organizations": return (200, Data("[]".utf8))
            default:
                if req.url!.path.hasSuffix("/messages") { return (200, msgData) }
                return (200, Data("{}".utf8))
            }
        }

        let model = DesktopModel(isCyberSAM: true)
        model.transport = URLSession(configuration: config)
        model.connected = true
        model.historyLoaded = true
        model.imageAttachmentsAvailable = true
        model.desktopAgentRoutingAvailable = true
        model.recoveryAvailable = true
        model.archiveAvailable = true
        model.bridge = BridgeStatus(running: true, pid: 100, channels: [
            ChannelHealth(platform: "feishu", state: "online", detail: "已连接飞书机器人", changed_at: now - 60)
        ])
        model.desktopAgents = agents
        model.conversations = [c1, c2, c3]
        model.selection = c1.id
        model.loadedConversation = c1.id
        model.messages = messages
        return model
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
        config.protocolClasses = [PolishMockProtocol.self]
        model.transport = URLSession(configuration: config)
        model.connected = true
        PolishMockProtocol.handler = { request in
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

    @MainActor static func renderListeners(to dir: URL) async throws {
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let model = sampleModel()
        model.documentWatchAvailable = true
        let rule: [String: Any] = ["enabled": true, "revision": 1, "excluded_documents": [], "excluded_authors": []]
        let direct: [String: Any] = ["source": "direct", "rule": rule, "applied": 1, "checked": Date().timeIntervalSince1970, "state": "online",
                                    "scope": ["configured": true, "owner_only": true]]
        let doc: [String: Any] = ["settings": ["enabled": true, "local": true, "feishu": true, "automatic": false,
            "allow_feishu_write": false, "receipt": "off", "revision": 1], "baseline": true,
            "document": ["title": "架构设计笔记", "local_path": "notes/architecture.md", "wiki_node_token": "sample"],
            "monitor": ["local_checked": ISO8601DateFormatter().string(from: Date()), "feishu_checked": ISO8601DateFormatter().string(from: Date()), "worker_heartbeat": ISO8601DateFormatter().string(from: Date()), "local_mode": "fsevents",
                        "feishu_mode": "version-check"], "jobs": [], "notifications_available": false, "worker_running": true]
        let rows = try JSONSerialization.data(withJSONObject: [direct])
        let watch = try JSONSerialization.data(withJSONObject: doc)
        PolishMockProtocol.handler = { req in
            switch req.url?.path {
            case "/external-listeners": return (200, rows)
            case "/document-watch": return (200, watch)
            default: return (404, Data())
            }
        }
        let nav = SettingsNavigation()
        nav.select(.externalServices)
        let theme = ThemeStore()
        let root = SettingsWorkspace().environmentObject(model).environmentObject(nav)
            .environmentObject(theme).environmentObject(WorkspacePanels()).background(Color(nsColor: .windowBackgroundColor))
        for (name, appearance) in [("light", NSAppearance.Name.aqua), ("dark", .darkAqua)] {
            try await renderSnapshot(root.preferredColorScheme(name == "light" ? .light : .dark),
                size: NSSize(width: 1000, height: 680), appearance: appearance, to: dir.appendingPathComponent(name + ".png"))
        }
    }

    @MainActor static func renderNativePreviews(to dir: URL) async throws {
        let size = NSSize(width: 1180, height: 800)

        func makeRoot(model: DesktopModel, theme: ThemeStore, nav: SettingsNavigation, panels: WorkspacePanels) -> some View {
            WorkspaceView()
                .modifier(ThemeRoot())
                .environmentObject(model)
                .environmentObject(theme)
                .environmentObject(nav)
                .environmentObject(panels)
        }

        // 1. Chat light (neutral)
        do {
            let model = sampleModel(); let theme = ThemeStore(); theme.mode = .light; theme.accent = .neutral
            let nav = SettingsNavigation(); let panels = WorkspacePanels()
            try await renderSnapshot(makeRoot(model: model, theme: theme, nav: nav, panels: panels), size: size, appearance: .aqua, to: dir.appendingPathComponent("chat-light.png"))
        }
        // 2. Chat dark (neutral)
        do {
            let model = sampleModel(); let theme = ThemeStore(); theme.mode = .dark; theme.accent = .neutral
            let nav = SettingsNavigation(); let panels = WorkspacePanels()
            try await renderSnapshot(makeRoot(model: model, theme: theme, nav: nav, panels: panels), size: size, appearance: .darkAqua, to: dir.appendingPathComponent("chat-dark.png"))
        }
        // 3. Chat light (blue accent)
        do {
            let model = sampleModel(); let theme = ThemeStore(); theme.mode = .light; theme.accent = .blue
            let nav = SettingsNavigation(); let panels = WorkspacePanels()
            try await renderSnapshot(makeRoot(model: model, theme: theme, nav: nav, panels: panels), size: size, appearance: .aqua, to: dir.appendingPathComponent("chat-blue.png"))
        }
        // 4. Settings appearance (dark)
        do {
            let model = sampleModel(); let theme = ThemeStore(); theme.mode = .dark; theme.accent = .neutral
            let nav = SettingsNavigation(); nav.open(); let panels = WorkspacePanels()
            try await renderSnapshot(makeRoot(model: model, theme: theme, nav: nav, panels: panels), size: size, appearance: .darkAqua, to: dir.appendingPathComponent("settings-dark.png"))
        }
        // 5. Settings appearance (light)
        do {
            let model = sampleModel(); let theme = ThemeStore(); theme.mode = .light; theme.accent = .neutral
            let nav = SettingsNavigation(); nav.open(); let panels = WorkspacePanels()
            try await renderSnapshot(makeRoot(model: model, theme: theme, nav: nav, panels: panels), size: size, appearance: .aqua, to: dir.appendingPathComponent("settings-light.png"))
        }
        // 6. Modal panel over CyberSAM Feishu permissions (light)
        do {
            let model = sampleModel(); let theme = ThemeStore(); theme.mode = .light; theme.accent = .blue
            let nav = SettingsNavigation(); nav.open(); nav.select(.permissions)
            let panels = WorkspacePanels()
            panels.present { close in
                PermissionEntryEditor(draft: PermissionEditor(user: false, index: nil, entry: Entry(id: "oc_demo", name: "产品研发群")),
                                      stream: false, platform: "feishu", close: close) { _ in close() }
            }
            try await renderSnapshot(makeRoot(model: model, theme: theme, nav: nav, panels: panels), size: size, appearance: .aqua, to: dir.appendingPathComponent("panel-modal.png"))
        }
        // 7. Chat details panel opened right from chat header (dark)
        do {
            let model = sampleModel(); let theme = ThemeStore(); theme.mode = .dark; theme.accent = .blue
            let nav = SettingsNavigation(); let panels = WorkspacePanels()
            panels.present(dismissOnOutsideTap: true) { close in
                ConversationDetailsView(embedded: false, close: close)
            }
            try await renderSnapshot(makeRoot(model: model, theme: theme, nav: nav, panels: panels), size: size, appearance: .darkAqua, to: dir.appendingPathComponent("details-panel.png"))
        }
        // 8 & 9. Rich text + LaTeX math (exact Feishu formula case + display equations, callout, task list, syntax highlight)
        for (fileName, mode, appName) in [
            ("rich-math-light.png", AppearanceMode.light, NSAppearance.Name.aqua),
            ("rich-math-dark.png", AppearanceMode.dark, NSAppearance.Name.darkAqua)
        ] {
            let model = sampleModel()
            let now = Date().timeIntervalSince1970
            let richMessages: [ChatMessage] = [
                ChatMessage(id: 10, role: "user", sender_id: "ou_owner", sender_name: "高江", corp_id: "",
                            text: "解释一下", files: [], status: "saved", created_at: now - 60, execution: nil, message_key: "r1"),
                ChatMessage(id: 11, role: "assistant", sender_id: "assistant", sender_name: "cyberSam", corp_id: "",
                            text: #"""
                            这段用于测试公式在飞书文档中的显示效果：

                            - 行内公式随文字排列。示例 \(E=mc^2\) 是质能等价公式，\(E\) 表示能量，\(m\) 表示质量，\(c\) 表示真空中的光速。
                            - 块级公式单独成行，示例 \(\sum_{i=1}^{n}x_i=X\) 表示把 \(x_1\) 到 \(x_n\) 相加，结果为 \(X\)。

                            $ 或 $$ 是公式标记；实际是否正确显示为行内或块级形式，取决于写入方式及飞书的渲染支持。

                            $$
                            \text{Attention}(Q, K, V) = \operatorname{softmax}\left(\frac{QK^T}{\sqrt{d_k}}\right)V
                            $$

                            > [!TIP]
                            > 原生富文本现支持 **LaTeX 公式**、`行内代码`、[安全外链](https://example.com)、语法高亮与任务清单。

                            - [x] 行内与块级公式（`\(...\)` / `\[...\]` / `$...$` / `$$...$$`）
                            - [x] 代码块语法高亮与 `复制` 状态反馈

                            ```python
                            # 归一化注意力权重
                            def attention_scale(d_k: int) -> float:
                                return 1.0 / (d_k ** 0.5)
                            ```

                            - 含多项行内代码：`AGENTS.md`、`README.md`、`docs/standards`、`docs/architecture`、`projects`、`requirements`、`templates`。
                            - 粗体嵌套行内代码：因此**目前不能读取任何 `codespace` 项目代码**。
                            """#,
                            files: [], status: "generated", created_at: now - 20, execution: nil, message_key: "r1:reply")
            ]
            model.messages = richMessages
            let msgData = (try? JSONEncoder().encode(richMessages)) ?? Data("[]".utf8)
            let prevHandler = PolishMockProtocol.handler
            PolishMockProtocol.handler = { req in
                if req.url!.path.hasSuffix("/messages") { return (200, msgData) }
                return prevHandler(req)
            }
            let theme = ThemeStore(); theme.mode = mode; theme.accent = .neutral
            let nav = SettingsNavigation(); let panels = WorkspacePanels()
            try await renderSnapshot(makeRoot(model: model, theme: theme, nav: nav, panels: panels),
                                     size: NSSize(width: 1180, height: 920), appearance: appName,
                                     to: dir.appendingPathComponent(fileName))
        }
        // 10 & 11. Composer @ mention popup in light and dark modes + selected capsule state
        try await renderMentionPreviews(to: dir)
    }

    static func testComposerMentionLogic() {
        let settings = DesktopAgentSettings(
            revision: 3,
            default_id: "codex",
            agents: [
                DesktopAgentEntry(id: "codex", name: "Codex", alias: "codex", kind: "codex", enabled: true),
                DesktopAgentEntry(id: "atlas", name: "ArchAtlas Memory", alias: "atlas", kind: "http", enabled: true, url: "http://127.0.0.1:18894/v1/chat/completions", model: "atlas"),
                DesktopAgentEntry(id: "deepseek", name: "DeepSeek Harness", alias: "deepseek", kind: "http", enabled: true, url: "http://127.0.0.1:18895/v1/chat/completions", model: "dsh"),
                DesktopAgentEntry(id: "trae", name: "TRAE 个人版", alias: "trae", kind: "http", enabled: true, url: "http://127.0.0.1:18896/v1/chat/completions", model: "trae"),
                DesktopAgentEntry(id: "disabled", name: "已停用助手", alias: "off", kind: "http", enabled: false, url: "http://127.0.0.1:18899/v1/chat/completions", model: "off")
            ],
            issues: ["trae": "本地服务未读取到所配凭据"]
        )

        // Trigger detection across positions & scripts.
        precondition(ComposerMention.detect(in: "@", selectedRange: NSRange(location: 1, length: 0), hasMarkedText: false)
                     == ComposerMentionToken(triggerRange: NSRange(location: 0, length: 1), query: ""))
        precondition(ComposerMention.detect(in: "帮我看看@tr", selectedRange: NSRange(location: 7, length: 0), hasMarkedText: false)
                     == ComposerMentionToken(triggerRange: NSRange(location: 4, length: 3), query: "tr"))
        precondition(ComposerMention.detect(in: "总结一下 ＠个人", selectedRange: NSRange(location: 8, length: 0), hasMarkedText: false)
                     == ComposerMentionToken(triggerRange: NSRange(location: 5, length: 3), query: "个人"))

        // Non-trigger guards: IME composition, selection range, emails, inline/fenced code, trailing text after space.
        precondition(ComposerMention.detect(in: "@", selectedRange: NSRange(location: 1, length: 0), hasMarkedText: true) == nil)
        precondition(ComposerMention.detect(in: "@tr", selectedRange: NSRange(location: 1, length: 2), hasMarkedText: false) == nil)
        precondition(ComposerMention.detect(in: "git@gitee.com", selectedRange: NSRange(location: 9, length: 0), hasMarkedText: false) == nil)
        precondition(ComposerMention.detect(in: "示例 `@decorator`", selectedRange: NSRange(location: 9, length: 0), hasMarkedText: false) == nil)
        precondition(ComposerMention.detect(in: "```python\n@patch", selectedRange: NSRange(location: 16, length: 0), hasMarkedText: false) == nil)
        precondition(ComposerMention.detect(in: "@codex 帮我总结", selectedRange: NSRange(location: 11, length: 0), hasMarkedText: false) == nil)

        // Filtering & ranking (disabled excluded, alias prefix > name prefix > substring).
        let allEnabled = ComposerMention.candidates(from: settings, query: "")
        precondition(allEnabled.map(\.id) == ["codex", "atlas", "deepseek", "trae"], "Disabled agents must be excluded")
        let filteredAlias = ComposerMention.candidates(from: settings, query: "deep")
        precondition(filteredAlias.map(\.id) == ["deepseek"])
        let filteredChinese = ComposerMention.candidates(from: settings, query: "个人")
        precondition(filteredChinese.map(\.id) == ["trae"])
        precondition(ComposerMention.isSelectable(settings.agents[2], in: settings))
        precondition(!ComposerMention.isSelectable(settings.agents[3], in: settings), "Agent with issue must not be selectable")

        // Replacement & cursor normalization to single leading @alias.
        let deepseek = settings.agents[2]
        let atlas = settings.agents[1]

        let r1 = ComposerMention.apply(agent: deepseek, to: "@",
                                       token: ComposerMentionToken(triggerRange: NSRange(location: 0, length: 1), query: ""),
                                       settings: settings)
        precondition(r1.text == "@deepseek " && r1.caretUTF16 == 10, "Unexpected empty apply: \(r1)")

        let r2 = ComposerMention.apply(agent: deepseek, to: "帮我看看 @deep",
                                       token: ComposerMentionToken(triggerRange: NSRange(location: 5, length: 5), query: "deep"),
                                       settings: settings)
        precondition(r2.text == "@deepseek 帮我看看" && r2.caretUTF16 == ("@deepseek 帮我看看" as NSString).length, "Unexpected suffix apply: \(r2)")

        let r3 = ComposerMention.apply(agent: atlas, to: "@deepseek 帮我看看@at",
                                       token: ComposerMentionToken(triggerRange: NSRange(location: 14, length: 3), query: "at"),
                                       settings: settings)
        precondition(r3.text == "@atlas 帮我看看" && r3.caretUTF16 == ("@atlas 帮我看看" as NSString).length, "Switching mention must replace leading @alias: \(r3)")

        let r4 = ComposerMention.apply(agent: atlas, to: "先看这里 @at 再看那里",
                                       token: ComposerMentionToken(triggerRange: NSRange(location: 5, length: 3), query: "at"),
                                       settings: settings)
        precondition(r4.text == "@atlas 先看这里 再看那里" && r4.caretUTF16 == ("@atlas 先看这里 " as NSString).length, "Mid-sentence apply mismatch: \(r4)")

        precondition(ComposerMention.activeLeadingAgent(in: "@atlas 帮我看看", settings: settings)?.id == "atlas")
        let cleared = ComposerMention.clearingLeadingMention(in: "@atlas 帮我看看", settings: settings)
        precondition(cleared.text == "帮我看看")
    }

    @MainActor static func findComposerEditors(in view: NSView) -> [ImagePasteTextView] {
        var found: [ImagePasteTextView] = []
        if let editor = view as? ImagePasteTextView { found.append(editor) }
        for sub in view.subviews { found.append(contentsOf: findComposerEditors(in: sub)) }
        return found
    }

    @MainActor static func testComposerMentionInteractiveFlow() async throws {
        let model = sampleModel()
        model.desktopAgents = DesktopAgentSettings(
            revision: 2,
            default_id: "codex",
            agents: [
                DesktopAgentEntry(id: "codex", name: "Codex", alias: "codex", kind: "codex", enabled: true),
                DesktopAgentEntry(id: "atlas", name: "ArchAtlas Memory", alias: "atlas", kind: "http", enabled: true, url: "http://127.0.0.1:18894/v1/chat/completions", model: "atlas"),
                DesktopAgentEntry(id: "deepseek", name: "DeepSeek Harness", alias: "deepseek", kind: "http", enabled: true, url: "http://127.0.0.1:18895/v1/chat/completions", model: "dsh"),
                DesktopAgentEntry(id: "offline", name: "离线测试后端", alias: "offline", kind: "http", enabled: true, url: "http://127.0.0.1:18899/v1/chat/completions", model: "offline"),
                DesktopAgentEntry(id: "trae", name: "TRAE 个人版", alias: "trae", kind: "http", enabled: true, url: "http://127.0.0.1:18896/v1/chat/completions", model: "trae")
            ],
            issues: ["offline": "本地服务未读取到所配凭据"]
        )
        model.selection = "c3"
        model.loadedConversation = "c3"

        let theme = ThemeStore(); theme.mode = .light; theme.accent = .neutral
        let nav = SettingsNavigation()
        let panels = WorkspacePanels()
        let size = NSSize(width: 1180, height: 800)
        let root = WorkspaceView()
            .modifier(ThemeRoot())
            .environmentObject(model)
            .environmentObject(theme)
            .environmentObject(nav)
            .environmentObject(panels)
            .frame(width: size.width, height: size.height)
        let host = NSHostingView(rootView: root)
        let window = NSWindow(contentRect: NSRect(origin: .zero, size: size),
                              styleMask: [.titled, .closable, .fullSizeContentView], backing: .buffered, defer: false)
        window.titlebarAppearsTransparent = true
        window.titleVisibility = .hidden
        window.appearance = NSAppearance(named: .aqua)
        window.contentView = host
        window.center()
        window.makeKeyAndOrderFront(nil)
        defer { window.orderOut(nil) }

        func settle(_ ms: Int = 120) async throws {
            try await Task.sleep(for: .milliseconds(ms))
            host.layoutSubtreeIfNeeded()
            window.displayIfNeeded()
        }

        try await settle(450)
        guard let editor = findComposerEditors(in: host).first else {
            throw APIError(message: "Could not locate ImagePasteTextView in composer")
        }
        precondition(window.makeFirstResponder(editor), "Composer editor must accept first responder")
        try await settle(80)

        // 1. Type sentence + "@" and verify popup activates & renders visible candidates.
        editor.insertText("帮我梳理一下架构 @", replacementRange: editor.selectedRange())
        try await settle(160)
        precondition(editor.keyHandlers?.isActive == true, "Typing @ in desktop chat must activate mention popup")

        guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else {
            throw APIError(message: "Failed to create bitmap for mention popup OCR")
        }
        host.cacheDisplay(in: host.bounds, to: bitmap)
        guard let cgImage = bitmap.cgImage else {
            throw APIError(message: "Missing cgImage for mention popup OCR")
        }
        let ocr = VNRecognizeTextRequest()
        ocr.recognitionLanguages = ["zh-Hans", "en-US"]
        try VNImageRequestHandler(cgImage: cgImage).perform([ocr])
        let recognized = (ocr.results ?? []).compactMap { $0.topCandidates(1).first?.string }.joined(separator: "\n")
        precondition(recognized.contains("选择点名") && recognized.contains("ArchAtlas") && recognized.contains("DeepSeek"),
                     "Mention popup must render candidate names on screen, got:\n\(recognized)")

        // 2. Navigate down twice (Codex -> ArchAtlas Memory -> DeepSeek Harness) and press Return to confirm.
        editor.doCommand(by: #selector(NSResponder.moveDown(_:)))
        try await settle(60)
        editor.doCommand(by: #selector(NSResponder.moveDown(_:)))
        try await settle(60)
        editor.doCommand(by: #selector(NSResponder.insertNewline(_:)))
        try await settle(140)
        precondition(model.drafts["c3"] == "@deepseek 帮我梳理一下架构",
                     "Confirming mention must normalize @alias to start of draft, got: \(model.drafts["c3"] ?? "<nil>")")
        precondition(editor.keyHandlers?.isActive == false, "Popup must close immediately after confirming mention")

        // 3. Fullwidth ＠ + Escape dismissal stays dismissed while typing same token, then re-triggers on new @ + Tab.
        editor.insertText(" ＠", replacementRange: editor.selectedRange())
        try await settle(100)
        precondition(editor.keyHandlers?.isActive == true, "Fullwidth ＠ must also open mention popup")
        editor.doCommand(by: #selector(NSResponder.cancelOperation(_:)))
        try await settle(80)
        precondition(editor.keyHandlers?.isActive == false, "Escape must dismiss mention popup")
        editor.insertText("t", replacementRange: editor.selectedRange())
        try await settle(80)
        precondition(editor.keyHandlers?.isActive == false, "Typing further in Esc-dismissed token must remain dismissed")

        // Delete " ＠t" and type "@tr" -> skips unavailable @offline and selects @trae on Tab, replacing @deepseek!
        editor.deleteBackward(nil)
        editor.deleteBackward(nil)
        editor.deleteBackward(nil)
        try await settle(60)
        editor.insertText("@tr", replacementRange: editor.selectedRange())
        try await settle(100)
        precondition(editor.keyHandlers?.isActive == true, "New @tr must open filtered mention popup")
        editor.doCommand(by: #selector(NSResponder.insertTab(_:)))
        try await settle(140)
        precondition(model.drafts["c3"] == "@trae 帮我梳理一下架构",
                     "Tab confirm on @tr must replace @deepseek with @trae at start, got: \(model.drafts["c3"] ?? "<nil>")")

        // 4. Real mouse click on a rendered candidate row ("ArchAtlas") in the floating overlay.
        editor.insertText(" @", replacementRange: editor.selectedRange())
        try await settle(140)
        precondition(editor.keyHandlers?.isActive == true)
        guard let clickBitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else {
            throw APIError(message: "Failed to capture bitmap for mouse click check")
        }
        host.cacheDisplay(in: host.bounds, to: clickBitmap)
        guard let clickCG = clickBitmap.cgImage else {
            throw APIError(message: "Missing cgImage for mouse click check")
        }
        let clickOCR = VNRecognizeTextRequest()
        clickOCR.recognitionLanguages = ["zh-Hans", "en-US"]
        try VNImageRequestHandler(cgImage: clickCG).perform([clickOCR])
        guard let atlasObservation = (clickOCR.results ?? []).first(where: {
            $0.topCandidates(1).first?.string.contains("ArchAtlas") == true
        }) else {
            throw APIError(message: "Could not locate ArchAtlas candidate in popup via OCR")
        }
        let clickPointInWindow = NSPoint(
            x: atlasObservation.boundingBox.midX * size.width,
            y: atlasObservation.boundingBox.midY * size.height
        )
        // Popup candidate must sit strictly above the composer editor in window coordinates (higher Y in AppKit bottom-left coords).
        let editorTopInWindow = editor.convert(NSPoint(x: 0, y: 0), to: nil).y
        precondition(clickPointInWindow.y > editorTopInWindow + 12,
                     "Mention popup candidate (\(clickPointInWindow.y)) must float above composer (\(editorTopInWindow)), never overlapping it")
        for eventType in [NSEvent.EventType.leftMouseDown, .leftMouseUp] {
            if let mouseEvent = NSEvent.mouseEvent(
                with: eventType, location: clickPointInWindow, modifierFlags: [],
                timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: window.windowNumber,
                context: nil, eventNumber: 77, clickCount: 1, pressure: 1
            ) {
                window.sendEvent(mouseEvent)
            }
        }
        try await settle(160)
        precondition(model.drafts["c3"] == "@atlas 帮我梳理一下架构",
                     "Mouse clicking ArchAtlas row must update draft to @atlas, got: \(model.drafts["c3"] ?? "<nil>")")
        precondition(editor.keyHandlers?.isActive == false, "Mouse click selection must close popup")

        // 5. IME marked text must suppress popup interception.
        editor.insertText(" @", replacementRange: editor.selectedRange())
        try await settle(80)
        precondition(editor.keyHandlers?.isActive == true)
        editor.setMarkedText("nihao", selectedRange: NSRange(location: 5, length: 0), replacementRange: editor.selectedRange())
        try await settle(80)
        precondition(editor.hasMarkedText() && editor.keyHandlers?.isActive == false,
                     "Active IME marked text must disable mention popup key interception")
        editor.unmarkText()
        print("Composer @ mention interactive checks passed (OCR, mouse click, keyboard Up/Down/Enter/Tab/Esc, prefix replacement, IME guard)")
    }

    @MainActor static func renderMentionPreviews(to dir: URL) async throws {
        let size = NSSize(width: 1180, height: 800)
        for (fileName, mode, appearance, newChat) in [
            ("mention-popup-light.png", AppearanceMode.light, NSAppearance.Name.aqua, false),
            ("mention-popup-dark.png", AppearanceMode.dark, NSAppearance.Name.darkAqua, true)
        ] {
            let model = sampleModel()
            model.desktopAgents = DesktopAgentSettings(
                revision: 2,
                default_id: "codex",
                agents: [
                    DesktopAgentEntry(id: "codex", name: "Codex", alias: "codex", kind: "codex", enabled: true),
                    DesktopAgentEntry(id: "atlas", name: "ArchAtlas Memory", alias: "atlas", kind: "http", enabled: true, url: "http://127.0.0.1:18894/v1/chat/completions", model: "atlas"),
                    DesktopAgentEntry(id: "deepseek", name: "DeepSeek Harness", alias: "deepseek", kind: "http", enabled: true, url: "http://127.0.0.1:18895/v1/chat/completions", model: "dsh"),
                    DesktopAgentEntry(id: "trae", name: "TRAE 个人版", alias: "trae", kind: "http", enabled: true, url: "http://127.0.0.1:18896/v1/chat/completions", model: "trae")
                ]
            )
            model.selection = newChat ? nil : "c3"
            model.loadedConversation = newChat ? nil : "c3"
            let theme = ThemeStore(); theme.mode = mode; theme.accent = .blue
            let nav = SettingsNavigation(); let panels = WorkspacePanels()
            let root = WorkspaceView()
                .modifier(ThemeRoot())
                .environmentObject(model)
                .environmentObject(theme)
                .environmentObject(nav)
                .environmentObject(panels)
                .frame(width: size.width, height: size.height)
            let host = NSHostingView(rootView: root)
            let window = NSWindow(contentRect: NSRect(origin: .zero, size: size),
                                  styleMask: [.titled, .closable, .fullSizeContentView], backing: .buffered, defer: false)
            window.titlebarAppearsTransparent = true
            window.titleVisibility = .hidden
            window.appearance = NSAppearance(named: appearance)
            window.contentView = host
            window.center()
            window.makeKeyAndOrderFront(nil)
            defer { window.orderOut(nil) }
            try await Task.sleep(for: .milliseconds(550))
            host.layoutSubtreeIfNeeded()
            window.displayIfNeeded()
            if let editor = findComposerEditors(in: host).first {
                _ = window.makeFirstResponder(editor)
                try await Task.sleep(for: .milliseconds(80))
                editor.insertText(newChat ? "@" : "帮我核对一下本轮架构变更 @", replacementRange: editor.selectedRange())
                try await Task.sleep(for: .milliseconds(160))
                if !newChat {
                    editor.doCommand(by: #selector(NSResponder.moveDown(_:)))
                    try await Task.sleep(for: .milliseconds(100))
                }
            }
            host.layoutSubtreeIfNeeded()
            window.displayIfNeeded()
            guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else {
                throw APIError(message: "Failed to capture \(fileName)")
            }
            host.cacheDisplay(in: host.bounds, to: bitmap)
            guard let png = bitmap.representation(using: .png, properties: [:]) else {
                throw APIError(message: "Failed to encode \(fileName)")
            }
            try png.write(to: dir.appendingPathComponent(fileName))
            if !newChat, let editor = findComposerEditors(in: host).first {
                editor.doCommand(by: #selector(NSResponder.insertNewline(_:)))
                try await Task.sleep(for: .milliseconds(140))
                host.layoutSubtreeIfNeeded()
                window.displayIfNeeded()
                if let selectedBitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) {
                    host.cacheDisplay(in: host.bounds, to: selectedBitmap)
                    if let selectedPNG = selectedBitmap.representation(using: .png, properties: [:]) {
                        try selectedPNG.write(to: dir.appendingPathComponent("mention-selected-light.png"))
                    }
                }
            }
        }
    }
}
