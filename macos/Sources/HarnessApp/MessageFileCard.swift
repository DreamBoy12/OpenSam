import SwiftUI

struct FilePreview: Decodable {
    let status: String
    let text: String
    let note: String
    let truncated: Bool
    var label: String {
        switch status {
        case "parsed": return "已提取内容"
        case "partial": return "已读取部分内容"
        case "empty": return "空文件"
        case "encrypted": return "文件已加密"
        case "needs_ocr": return "需要文字识别"
        case "dependency_missing": return "缺少解析组件"
        case "limit_exceeded": return "超出解析限制"
        case "unsupported": return "已保存，暂不支持解析"
        default: return "已保存，暂无法解析"
        }
    }
}

struct MessageFileCard: View {
    @EnvironmentObject var model: DesktopModel
    @EnvironmentObject private var panels: WorkspacePanels
    let attachment: ImageAttachment
    let conversationID: String
    var saveDestination: (String) -> URL? = { filename in
        let panel = NSSavePanel()
        panel.nameFieldStringValue = filename
        return panel.runModal() == .OK ? panel.url : nil
    }
    @State private var failure: String?
    @State private var saving = false
    var body: some View {
        HStack(spacing: 10) {
            Image(systemName: "doc.text").font(.system(size: 20)).foregroundStyle(.secondary)
            VStack(alignment: .leading, spacing: 4) {
                Text(attachment.filename ?? "文件").lineLimit(1)
                Text(ByteCountFormatter.string(fromByteCount: Int64(attachment.size), countStyle: .file)).font(.caption).foregroundStyle(.secondary)
            }
            Spacer()
            Button("查看内容") {
                panels.present { close in
                    MessageFilePreview(attachment: attachment, conversationID: conversationID, close: close)
                }
            }.buttonStyle(.plain).disabled(!attachment.available)
            Button(saving ? "正在保存…" : "保存原件") { save() }.buttonStyle(.plain).disabled(saving || !attachment.available)
        }.font(.system(size: 12)).padding(12)
            .workspaceGlass(in: RoundedRectangle(cornerRadius: 10))
            .alert("文件保存失败", isPresented: Binding(get: { failure != nil && !panels.isPresented }, set: { if !$0 { failure = nil } })) {
                Button("确定") { failure = nil }
            } message: { Text(failure ?? "") }
    }
    private func save() {
        guard let url = saveDestination(attachment.filename ?? "attachment.bin") else { return }
        saving = true
        Task {
            defer { saving = false }
            do { try await model.documentData(cid: conversationID, aid: attachment.id).write(to: url, options: .atomic) }
            catch { failure = "无法保存文件，请检查连接与目标目录权限。" }
        }
    }
}

private struct MessageFilePreview: View {
    @EnvironmentObject private var model: DesktopModel
    let attachment: ImageAttachment
    let conversationID: String
    let close: () -> Void
    @State private var preview: FilePreview?
    @State private var failed = false

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text(attachment.filename ?? "文件").font(.headline)
                Spacer()
                Button("关闭", action: close).keyboardShortcut(.cancelAction)
            }
            if let preview {
                Text(preview.label).font(.subheadline)
                Text(preview.note).font(.caption).foregroundStyle(.secondary)
                ScrollView {
                    Text(preview.text.isEmpty ? "没有可显示的正文。" : preview.text)
                        .font(.system(size: 13)).textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
            } else if failed {
                Text("文件内容读取失败，请关闭后重试。").foregroundStyle(.orange)
            } else {
                ProgressView("正在读取文件内容…")
            }
        }.padding(24).frame(width: 680, height: 500)
        .task {
            do { preview = try await model.request(DesktopModel.imagePath(cid: conversationID, aid: attachment.id)) }
            catch { failed = true }
        }
    }
}
