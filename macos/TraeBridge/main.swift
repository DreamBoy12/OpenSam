import AppKit
import ApplicationServices
import Foundation

struct BridgeError: Error {
    let message: String
    init(_ message: String) { self.message = message }
}

let rawArgs = CommandLine.arguments
let hasProject = rawArgs.count >= 2 && rawArgs[rawArgs.count - 2] == "--project"
let project = hasProject ? rawArgs.last! : ""
func argument(_ flag: String) -> String? {
    guard let index = rawArgs.firstIndex(of: flag), index + 1 < rawArgs.count else { return nil }
    return rawArgs[index + 1]
}
let receipts = URL(fileURLWithPath: argument("--receipts") ?? NSTemporaryDirectory())
let projectButton = "与 \(project) 对话"
let traeBundle = argument("--target") ?? ""
let composeRole = "AXTextArea"

func value(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
    var result: CFTypeRef?
    guard AXUIElementCopyAttributeValue(element, name as CFString, &result) == .success else { return nil }
    return result
}

func axElement(_ raw: CFTypeRef?) -> AXUIElement? {
    guard let raw, CFGetTypeID(raw) == AXUIElementGetTypeID() else { return nil }
    return (raw as! AXUIElement)
}

func text(_ element: AXUIElement, _ name: String) -> String {
    return value(element, name) as? String ?? ""
}

func nodes(_ root: AXUIElement) -> [AXUIElement] {
    var result = [root]
    var index = 0
    while index < result.count && index < 1500 {
        result += value(result[index], kAXChildrenAttribute) as? [AXUIElement] ?? []
        index += 1
    }
    return result
}

func named(_ element: AXUIElement, _ name: String, role: String) -> Bool {
    return text(element, kAXRoleAttribute) == role &&
        [kAXTitleAttribute, kAXDescriptionAttribute, kAXValueAttribute].contains { text(element, $0) == name }
}

func press(_ element: AXUIElement) throws {
    guard AXUIElementPerformAction(element, kAXPressAction as CFString) == .success else {
        throw BridgeError("TRAE 未接受该控件的辅助功能操作。")
    }
}

func screenFrame(_ element: AXUIElement) -> CGRect? {
    guard let location = value(element, kAXPositionAttribute),
          let size = value(element, kAXSizeAttribute),
          CFGetTypeID(location) == AXValueGetTypeID(),
          CFGetTypeID(size) == AXValueGetTypeID() else { return nil }
    var corner = CGPoint.zero
    var dimensions = CGSize.zero
    guard AXValueGetValue(location as! AXValue, .cgPoint, &corner),
          AXValueGetValue(size as! AXValue, .cgSize, &dimensions),
          dimensions.width > 0, dimensions.height > 0 else { return nil }
    return CGRect(origin: corner, size: dimensions)
}

func hoverPoint(_ element: AXUIElement, in window: AXUIElement, app: AXUIElement, pid: pid_t) -> CGPoint? {
    guard NSWorkspace.shared.frontmostApplication?.processIdentifier == pid,
          let focused = axElement(value(app, kAXFocusedWindowAttribute)), CFEqual(focused, window),
          let rowFrame = screenFrame(element), let windowFrame = screenFrame(window) else { return nil }
    let point = CGPoint(x: rowFrame.midX, y: rowFrame.midY)
    return windowFrame.contains(point) ? point : nil
}

func waitFor<T>(_ seconds: TimeInterval, _ find: () -> T?) -> T? {
    let deadline = ProcessInfo.processInfo.systemUptime + seconds
    repeat {
        if let found = find() { return found }
        Thread.sleep(forTimeInterval: 0.12)
    } while ProcessInfo.processInfo.systemUptime < deadline
    return nil
}

func projectTaskButton(_ window: AXUIElement) -> AXUIElement? {
    guard var section = nodes(window).first(where: { named($0, projectButton, role: "AXButton") }) else {
        return nil
    }
    for _ in 0..<5 {
        guard let parent = axElement(value(section, kAXParentAttribute)) else { return nil }
        section = parent
        let scope = nodes(section)
        let otherProjects = scope.filter { node in
            text(node, kAXRoleAttribute) == "AXButton" &&
                [kAXTitleAttribute, kAXDescriptionAttribute].contains { attribute in
                    let name = text(node, attribute)
                    return name.hasPrefix("与 ") && name.hasSuffix(" 对话") && name != projectButton
                }
        }
        if !otherProjects.isEmpty { return nil }
        let buttons = scope.filter { named($0, "新建任务", role: "AXButton") }
        if buttons.count == 1 { return buttons[0] }
    }
    return nil
}

func newTaskButton(_ window: AXUIElement) -> AXUIElement? {
    // The sidebar's global New Task has visible text. Project hover actions are icon-only.
    let buttons = nodes(window).filter { element in
        guard text(element, kAXRoleAttribute) == "AXButton" else { return false }
        let title = [kAXTitleAttribute, kAXDescriptionAttribute, kAXValueAttribute].map { text(element, $0) }
        return title.contains(where: { $0 == "新建任务" || $0.hasPrefix("新建任务 ⌘") })
            && nodes(element).contains { named($0, "新建任务", role: "AXStaticText") }
    }
    return buttons.count == 1 ? buttons[0] : nil
}

func projectApprovalControl(_ element: AXUIElement) -> Bool {
    guard text(element, kAXRoleAttribute) == "AXButton" else { return false }
    return [kAXTitleAttribute, kAXDescriptionAttribute, kAXValueAttribute].contains {
        supportsTRAEApproval(text(element, $0), selectedProject: hasProject)
    }
}

func hasSelectedProject(_ elements: [AXUIElement]) -> Bool {
    elements.contains { element in
        guard named(element, "清除项目选择", role: "AXButton"),
              let picker = axElement(value(element, kAXParentAttribute)) else { return false }
        return nodes(picker).contains { named($0, project, role: "AXStaticText") }
    }
}

func composerButtons(_ composer: AXUIElement) -> [AXUIElement] {
    var section = composer
    for _ in 0..<4 {
        guard let parent = axElement(value(section, kAXParentAttribute)) else { return [] }
        section = parent
        let scope = nodes(section)
        if scope.contains(where: projectApprovalControl) {
            return scope.filter { text($0, kAXRoleAttribute) == "AXButton" }
        }
    }
    return []
}

func sessionButton(_ window: AXUIElement, _ firstJob: String) -> AXUIElement? {
    let needle = hasProject ? "[opensam-project] " + firstJob : "bridge-" + firstJob
    for node in nodes(window) {
        let role = text(node, kAXRoleAttribute)
        if role == composeRole { continue }
        let matched = [kAXTitleAttribute, kAXDescriptionAttribute, kAXValueAttribute].contains {
            text(node, $0).contains(needle)
        }
        if !matched { continue }
        if role == "AXButton" { return node }
        var current = node
        for _ in 0..<4 {
            guard let parent = axElement(value(current, kAXParentAttribute)) else { break }
            if text(parent, kAXRoleAttribute) == "AXButton" { return parent }
            current = parent
        }
    }
    return nil
}

func checkProbeActive() throws {
    if let ticket = argument("--probe-active"), !FileManager.default.fileExists(atPath: ticket) {
        throw BridgeError("本次连接检测已结束。")
    }
}

func send(_ marker: String, continuing firstJob: String? = nil) throws {
    try checkProbeActive()
    guard AXIsProcessTrusted() else { throw BridgeError("请为 OpenSam TRAE Bridge 授予 macOS 辅助功能权限。") }
    guard let running = NSRunningApplication.runningApplications(withBundleIdentifier: traeBundle).first else {
        throw BridgeError("请先打开已登录的 TRAE 个人版和 Agent 窗口。")
    }
    let pid = running.processIdentifier
    let app = AXUIElementCreateApplication(pid)
    AXUIElementSetMessagingTimeout(app, 0.6)
    _ = running.activate(options: [])
    guard let window = waitFor(5, { () -> AXUIElement? in
        let windows = value(app, kAXWindowsAttribute) as? [AXUIElement] ?? []
        let candidates = windows.filter { window in
            nodes(window).contains { named($0, projectButton, role: "AXButton") }
        }
        if let active = axElement(value(app, kAXFocusedWindowAttribute)),
           let current = candidates.first(where: { CFEqual($0, active) }) { return current }
        return candidates.count == 1 ? candidates.first : nil
    }) else {
        throw BridgeError("请在 TRAE 的 Agent 窗口添加选定的项目文件夹，并核对项目显示名。")
    }
    _ = AXUIElementPerformAction(window, kAXRaiseAction as CFString)
    let composer: AXUIElement
    if let firstJob {
        if !firstJob.isEmpty, let target = sessionButton(window, firstJob) {
            try? press(target)
            Thread.sleep(forTimeInterval: 0.25)
        }
        guard let existing = waitFor(4, { () -> AXUIElement? in
            let all = nodes(window)
            guard !all.contains(where: { named($0, "清除项目选择", role: "AXButton") }),
                  all.contains(where: projectApprovalControl) else { return nil }
            let fields = all.filter {
                text($0, kAXRoleAttribute) == composeRole && !composerButtons($0).isEmpty
            }
            return fields.count == 1 ? fields[0] : nil
        }), text(existing, kAXValueAttribute).trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            throw BridgeError("无法确认已绑定的 TRAE 会话、空白输入框或当前访问模式。")
        }
        composer = existing
    } else {
        let previousPointer = CGEvent(source: nil)?.location
        var movedPointer: CGPoint?
        defer {
            if let movedPointer, let previousPointer, let current = CGEvent(source: nil)?.location,
               abs(current.x - movedPointer.x) < 2, abs(current.y - movedPointer.y) < 2,
               let move = CGEvent(mouseEventSource: nil, mouseType: .mouseMoved,
                                  mouseCursorPosition: previousPointer, mouseButton: .left) {
                move.post(tap: .cghidEventTap)
            }
        }
        if projectTaskButton(window) == nil,
           let item = nodes(window).first(where: { named($0, projectButton, role: "AXButton") }),
           let point = waitFor(2, { hoverPoint(item, in: window, app: app, pid: pid) }),
           let movement = CGEvent(mouseEventSource: nil, mouseType: .mouseMoved,
                                  mouseCursorPosition: point, mouseButton: .left) {
            // Electron exposes the project actions only while the project row is hovered.
            movement.postToPid(pid)
            if waitFor(0.5, { projectTaskButton(window) }) == nil,
               hoverPoint(item, in: window, app: app, pid: pid) == point {
                CGWarpMouseCursorPosition(point)
                movement.post(tap: .cghidEventTap)
                movedPointer = point
            }
        }
        guard let newTask = waitFor(3, { projectTaskButton(window) }) ?? newTaskButton(window) else {
            throw BridgeError("找不到所选 TRAE 项目的新建任务入口。")
        }
        try checkProbeActive()
        try press(newTask)
        guard let created = waitFor(4, { () -> AXUIElement? in
            let all = nodes(window)
            guard hasSelectedProject(all),
                  all.contains(where: projectApprovalControl) else { return nil }
            let fields = all.filter { text($0, kAXRoleAttribute) == composeRole }
            return fields.count == 1 ? fields[0] : nil
        }), text(created, kAXValueAttribute).trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            throw BridgeError("请在 TRAE 的空白任务中核对所选项目和访问模式（完全访问或手动审批）。")
        }
        composer = created
    }
    let disabled = composerButtons(composer).filter { (value($0, kAXEnabledAttribute) as? Bool) == false }
    guard disabled.count == 1, let originalButton = disabled.first else {
        throw BridgeError("无法在 TRAE 专用会话中唯一识别发送控件。")
    }
    guard AXUIElementSetAttributeValue(composer, kAXFocusedAttribute as CFString, kCFBooleanTrue) == .success else {
        throw BridgeError("TRAE 会话输入框无法聚焦。")
    }
    guard let insert = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: true),
          let release = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: false) else {
        throw BridgeError("无法生成面向 TRAE 进程的输入事件。")
    }
    let units = Array(marker.utf16)
    insert.keyboardSetUnicodeString(stringLength: units.count, unicodeString: units)
    try checkProbeActive()
    insert.postToPid(pid)
    release.postToPid(pid)
    guard waitFor(3, { text(composer, kAXValueAttribute).trimmingCharacters(in: .whitespacesAndNewlines) == marker ? true : nil }) == true,
          NSWorkspace.shared.frontmostApplication?.processIdentifier == pid,
          let active = axElement(value(app, kAXFocusedWindowAttribute)),
          CFEqual(active, window) else {
        throw BridgeError("TRAE 草稿未按预期写入，未提交。")
    }
    guard let sendButton = waitFor(2, { composerButtons(composer).first {
        CFEqual($0, originalButton) && (value($0, kAXEnabledAttribute) as? Bool) == true
    } }) else {
        throw BridgeError("TRAE 已收到工单草稿，未找到由草稿启用的发送按钮。")
    }
    try checkProbeActive()
    try press(sendButton)
}

// Only the client's account controls and signed-in account menu supply display names.
func displayedAccount(_ label: String, inAccountControl: Bool) -> String? {
    let prefix = #"(?i)^(?:(?:当前账号|当前帐号|当前账户|账号|帐号|账户|用户名|昵称|current account|account|username)\s*[:：（(]\s*|(?:signed in as|logged in as)\s+)"#
    let trimmed = label.trimmingCharacters(in: .whitespacesAndNewlines)
    guard inAccountControl || trimmed.lowercased().hasPrefix("signed in as ") || trimmed.hasPrefix("当前账号：") else { return nil }
    if let range = trimmed.range(of: prefix, options: .regularExpression) {
        let name = String(trimmed[range.upperBound...]).trimmingCharacters(in: CharacterSet(charactersIn: " )）"))
        if !name.isEmpty && name.count <= 128 && !name.contains("\n") { return name }
    }
    if inAccountControl, let range = trimmed.range(of: #"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"#, options: .regularExpression) {
        return String(trimmed[range])
    }
    return nil
}

// Inspect visible account controls without activating a window, opening a menu, or posting input.
func inspectAccount() -> [String: Any] {
    let trusted = AXIsProcessTrusted()
    let target = argument("--app-path").map { URL(fileURLWithPath: $0).resolvingSymlinksInPath() }
    let expectedPID = argument("--account-pid").flatMap(Int32.init)
    let running = NSRunningApplication.runningApplications(withBundleIdentifier: traeBundle).first {
        (target == nil || $0.bundleURL?.resolvingSymlinksInPath() == target) &&
            (expectedPID == nil || $0.processIdentifier == expectedPID)
    }
    var result: [String: Any] = ["running": running != nil, "accessibility": trusted]
    guard trusted, let running else { return result }
    let app = AXUIElementCreateApplication(running.processIdentifier)
    AXUIElementSetMessagingTimeout(app, 0.35)
    var windows = value(app, kAXWindowsAttribute) as? [AXUIElement] ?? []
    if let menu = axElement(value(app, kAXMenuBarAttribute)) { windows.append(menu) }
    let signedOut: Set<String> = ["登录", "登录并打开 TRAE", "登录 TRAE", "登录以使用 TRAE", "Log in", "Sign in", "Sign in to TRAE"]
    let signedIn: Set<String> = ["退出登录", "登出", "账号与订阅", "前往账号管理", "Sign out", "Log out", "Account & Subscription"]
    var seenIn = false, seenOut = false
    var accounts = Set<String>()
    for window in windows {
        for element in nodes(window) {
            let role = text(element, kAXRoleAttribute)
            if role == "AXMenu", expectedPID != nil {
                let entries = value(element, kAXChildrenAttribute) as? [AXUIElement] ?? []
                let names = entries.map { text($0, kAXTitleAttribute) }
                if names.contains(where: signedIn.contains) {
                    for name in names { if let account = displayedAccount(name, inAccountControl: true) { accounts.insert(account) } }
                }
            }
            guard ["AXButton", "AXLink", "AXMenuItem", "AXPopUpButton"].contains(role) else { continue }
            let labels = [kAXTitleAttribute, kAXDescriptionAttribute, kAXHelpAttribute].map {
                text(element, $0).trimmingCharacters(in: .whitespacesAndNewlines)
            }
            seenIn = seenIn || labels.contains(where: signedIn.contains)
            seenOut = seenOut || labels.contains(where: signedOut.contains)
            if expectedPID != nil {
                let id = text(element, kAXIdentifierAttribute).lowercased()
                let accountControl = ["account", "avatar", "profile"].contains(where: { id.contains($0) })
                for label in labels {
                    if let account = displayedAccount(label, inAccountControl: accountControl) { accounts.insert(account) }
                }
            }
        }
    }
    if seenIn != seenOut { result["authorized"] = seenIn }
    if !seenOut, accounts.count == 1, let account = accounts.first { result["account"] = account }
    return result
}

let hexJob = "^[a-f0-9]{32}$"
let args = Array(rawArgs.prefix { $0 != "--target" })
let markerPrefix = "[opensam-project] "
if args.dropFirst().first == "--inspect-account" {
    let data = try JSONSerialization.data(withJSONObject: inspectAccount())
    print(String(decoding: data, as: UTF8.self))
} else if args.dropFirst().first == "--check-access" {
    print(AXIsProcessTrusted() ? "ready" : "permission-required")
} else if args.dropFirst().first == "--authorize" || args.count == 1 {
    let options = ["AXTrustedCheckOptionPrompt": true] as CFDictionary
    print(AXIsProcessTrustedWithOptions(options) ? "ready" : "permission-required")
} else if args.count == 3, args[1] == "--submit",
          args[2].range(of: hexJob, options: .regularExpression) != nil {
    let job = receipts
        .appendingPathComponent(args[2] + ".txt")
    let outcome: String
    do {
        try send(markerPrefix + args[2])
        outcome = "sent"
    } catch let error as BridgeError {
        outcome = error.message
    } catch {
        outcome = "TRAE 桌面桥接未能提交任务。"
    }
    try? outcome.write(to: job, atomically: true, encoding: .utf8)
} else if (args.count == 3 || args.count == 4), args[1] == "--continue",
          args[2].range(of: hexJob, options: .regularExpression) != nil,
          args.count == 3 || args[3].range(of: hexJob, options: .regularExpression) != nil {
    let job = receipts
        .appendingPathComponent(args[2] + ".txt")
    let firstJob = args.count == 4 ? args[3] : ""
    let outcome: String
    do {
        try send(markerPrefix + args[2], continuing: firstJob)
        outcome = "sent"
    } catch let error as BridgeError {
        outcome = error.message
    } catch {
        outcome = "TRAE 桌面桥接未能提交任务。"
    }
    try? outcome.write(to: job, atomically: true, encoding: .utf8)
}
