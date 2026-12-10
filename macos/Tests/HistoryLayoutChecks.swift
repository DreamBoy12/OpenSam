import AppKit
import SwiftUI

@main
struct HistoryLayoutChecks {
    @MainActor static func main() async throws {
        _ = NSApplication.shared
        NSApp.setActivationPolicy(.accessory)
        let model = DesktopModel()
        let conversation = Conversation(id: "sample", platform: "feishu", chat_id: "oc_sample",
            title: "合成会话", is_direct: 0, session_id: "", updated_at: 1)
        model.feishuLocalFollowupsAvailable = true
        model.selection = conversation.id
        model.loadedConversation = conversation.id
        model.conversations = [conversation]
        let picture = NSImage(size: NSSize(width: 430, height: 340), flipped: false) { rect in
            NSColor.systemBlue.setFill()
            rect.fill()
            return true
        }
        let pictureURL = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".png")
        let bitmap = NSBitmapImageRep(data: picture.tiffRepresentation!)!
        try bitmap.representation(using: .png, properties: [:])!.write(to: pictureURL)
        defer { try? FileManager.default.removeItem(at: pictureURL) }
        for id in stride(from: 1, to: 36, by: 2) {
            model.messages += [
                message(id, text: "历史问题", execution: execution(id, state: "completed"),
                        files: id == 35 ? [pictureURL.path] : []),
                message(id + 1, text: "历史答复及说明。\n\n这是正文的第二个段落。", replyTo: id)
            ]
        }
        let view = ChatView(conversation: conversation, identityActive: false)
            .environment(\.assistantProfile, AssistantProfile(customName: "本机测试助手"))
            .environmentObject(model)
            .environmentObject(WorkspacePanels())
            .environmentObject(ThemeStore())
            .frame(width: 880, height: 780)
        let host = NSHostingView(rootView: view)
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 880, height: 780),
            styleMask: [.titled], backing: .buffered, defer: false)
        window.contentView = host
        window.orderBack(nil)
        defer { window.orderOut(nil) }

        func layout() async throws {
            try await Task.sleep(for: .milliseconds(120))
            host.layoutSubtreeIfNeeded()
            window.displayIfNeeded()
        }
        try await layout()

        for id in stride(from: 37, to: 49, by: 2) {
            model.sendingConversations.insert(conversation.id)
            model.messages.append(message(id, text: "承接上一条的本机续问", execution: execution(id, state: "running")))
            try await layout()
            model.sendingConversations.remove(conversation.id)
            model.drafts[conversation.id] = "下一条草稿"
            model.messages[model.messages.count - 1] =
                message(id, text: "承接上一条的本机续问", execution: execution(id, state: "running"))
            try await layout()
            model.messages[model.messages.count - 1] =
                message(id, text: "承接上一条的本机续问", execution: execution(id, state: "completed"))
            model.messages.append(message(id + 1, text: "续问处理完毕。\n\n**答复保存在本机。**", replyTo: id))
            try await layout()
        }
        precondition(model.messages.last?.id == 48 && model.drafts[conversation.id] == "下一条草稿")
        print("Native chat layout finished six follow-up transitions")
    }

    static func execution(_ id: Int, state: String) -> ExecutionRecord {
        let now = Date().timeIntervalSince1970
        return ExecutionRecord(id: "run-\(id)", state: state, started_at: now - 2,
            updated_at: now, ended_at: state == "completed" ? now : nil, steps: [], has_older_steps: false)
    }

    static func message(_ id: Int, text: String, replyTo: Int? = nil, execution: ExecutionRecord? = nil,
                        files: [String] = []) -> ChatMessage {
        let question = replyTo == nil
        return ChatMessage(id: id, role: question ? "user" : "assistant",
            sender_id: question ? "local-owner" : "assistant", sender_name: question ? "我（本机）" : "SAM",
            corp_id: "", text: text, files: files, status: "generated", created_at: Date().timeIntervalSince1970,
            execution: execution, message_key: replyTo.map { "sample:\($0):reply" } ?? "sample:\(id)")
    }
}
