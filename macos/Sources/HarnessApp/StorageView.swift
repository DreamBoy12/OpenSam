import SwiftUI
import UniformTypeIdentifiers
import CryptoKit

struct StorageButton: View {
    let cid: String
    @EnvironmentObject private var panels: WorkspacePanels
    var body: some View {
        Button("附件空间") {
            panels.present { close in StorageView(cid: cid, close: close).id(cid) }
        }
    }
}

private struct ArchiveRecord: Decodable, Identifiable {
    let id, state, digest: String
    let size: Int64
    let created_at: Double
    var active: Bool { state == "archived" }
}
private struct StoragePage: Decodable {
    struct Usage: Decodable, Identifiable {
        var id: String { conversation_id }
        let conversation_id, title: String
        let originals, previews: Int64
    }
    struct Candidate: Decodable, Identifiable {
        let id, name: String
        let size: Int64
        let references: Int
    }
    let quota, hot_bytes, archive_bytes, database_bytes, expired_staging_bytes, batch_bytes: Int64
    let conversations: [Usage]
    let candidates: [Candidate]
    let bundles: [ArchiveRecord]
    let busy: Bool
    let proposal: String
}
private struct CreatedArchive: Decodable { let id: String }
private struct ArchiveReceipt: Decodable { let saved: Bool }
private enum StorageAction: String, Identifiable {
    case archive = "释放活动副本", restore = "恢复活动副本", remove = "移除归档副本"
    var id: Self { self }
}

struct StorageView: View {
    @EnvironmentObject var model: DesktopModel
    let cid: String
    let close: () -> Void
    @State private var epoch = -1
    @State private var page: StoragePage?
    @State private var busy = false
    @State private var error: String?
    @State private var selected: ArchiveRecord?
    @State private var action: StorageAction?
    private var path: String { DesktopModel.conversationPath(cid) }
    private var current: Bool { model.connected && model.selection == cid && epoch == model.connectionGeneration }
    private func bytes(_ size: Int64) -> String {
        ByteCountFormatter.string(fromByteCount: size, countStyle: .file)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("附件空间").font(.headline)
                Spacer()
                Button("刷新") { run {} }.disabled(busy || !current)
                Button("关闭", action: close).keyboardShortcut(.cancelAction)
            }
            if let error { Text(error).foregroundStyle(.orange).textSelection(.enabled) }
            ScrollView {
                if let page {
                    VStack(alignment: .leading, spacing: 12) {
                        Text("活动空间已用 \(bytes(page.hot_bytes))，剩余 \(bytes(max(0, page.quota - page.hot_bytes)))")
                        Text("本地归档 \(bytes(page.archive_bytes)) · 会话数据库 \(bytes(page.database_bytes)) · 到期可回收 \(bytes(page.expired_staging_bytes))").font(.callout)
                        DisclosureGroup("各会话原件与预览") {
                            ForEach(page.conversations) { row in
                                LabeledContent(row.title, value: "\(bytes(row.originals)) / \(bytes(row.previews))")
                            }
                        }
                        Divider()
                        if !page.candidates.isEmpty {
                            DisclosureGroup("本会话待归档 \(page.candidates.count) 项 · \(bytes(page.batch_bytes))") {
                                ForEach(page.candidates) { item in
                                    LabeledContent(item.name, value: "\(bytes(item.size)) · \(item.references) 处引用")
                                }
                            }
                            Button("生成并校验归档") { run {
                                let _: CreatedArchive = try await model.request(path + "/archives", method: "POST",
                                    body: JSONEncoder().encode(["proposal":page.proposal]), timeout: 60)
                            } }
                        } else { Text("本会话没有待归档的活动附件。").foregroundStyle(.secondary) }
                        if page.busy { Text("这段会话仍有任务或记忆待处理，结束后可释放或恢复活动副本。").foregroundStyle(.secondary) }
                        ForEach(page.bundles) { record in
                            Divider()
                            Text(Date(timeIntervalSince1970: record.created_at), style: .date)
                            Text("\(record.active ? "已归档" : record.state == "restored" ? "已恢复" : "已校验") · \(bytes(record.size)) · \(record.id.prefix(8))")
                            HStack {
                                Button("导出 ZIP") { run { try await export(record) } }
                                Button("从导出修复") { run { try await repair(record) } }
                                Button(record.active ? StorageAction.restore.rawValue : StorageAction.archive.rawValue) {
                                    selected = record; action = record.active ? .restore : .archive
                                }.disabled(page.busy)
                                if !record.active {
                                    Button("移除归档副本") { selected = record; action = .remove }
                                }
                            }
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading)
                } else if busy { ProgressView() }
            }.disabled(busy || !current)
        }.padding(22).frame(width: 590, height: 470)
        .task { epoch = model.connectionGeneration; run {} }
        .onChange(of: model.connectionGeneration) { _ in close() }
        .onChange(of: model.selection) { value in if value != cid { close() } }
        .alert(item: $action) { action in
            Alert(title: Text(action.rawValue), message: Text(action == .archive
                ? "将校验原件、预览和消息引用，再释放活动空间。历史消息会从本地 ZIP 读取资料。"
                : action == .restore ? "将校验归档并恢复到活动空间。" : "将移除本地 ZIP。已恢复的活动原件可继续使用。"),
                primaryButton: .default(Text(action.rawValue)) {
                    guard let record = selected else { return }
                    run {
                        let base = path + "/archives/" + record.id
                        let _: ArchiveReceipt = try await model.request(
                            base + (action == .remove ? "" : action == .archive ? "/archive" : "/restore"),
                            method: action == .remove ? "DELETE" : "POST", timeout: 60)
                    }
                }, secondaryButton: .cancel(Text("取消")))
        }
    }

    private func run(_ operation: @escaping @MainActor () async throws -> Void) {
        guard current, !busy else { return }
        busy = true; error = nil
        Task { @MainActor in
            defer { busy = false }
            do {
                guard current else { return }
                try await operation()
                guard current else { return }
                let result: StoragePage = try await model.request(path + "/storage")
                if current { page = result }
            } catch { if current { self.error = error.localizedDescription } }
        }
    }

    private func export(_ record: ArchiveRecord) async throws {
        let data = try await model.archiveBytes(path + "/archives/" + record.id)
        guard current else { return }
        guard data.count == record.size, SHA256.hash(data: data).map({ String(format: "%02x", $0) }).joined() == record.digest else {
            throw APIError(message: "归档下载校验失败。")
        }
        let panel = NSSavePanel()
        panel.nameFieldStringValue = "SAM-\(record.id).zip"; panel.allowedContentTypes = [.zip]
        if panel.runModal() == .OK, current, let url = panel.url { try data.write(to: url, options: .atomic) }
    }

    private func repair(_ record: ArchiveRecord) async throws {
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.zip]; panel.allowsMultipleSelection = false
        guard panel.runModal() == .OK, current, let url = panel.url else { return }
        let meta = try url.resourceValues(forKeys: [.fileSizeKey,.isRegularFileKey])
        guard meta.isRegularFile == true, meta.fileSize == Int(record.size), record.size <= 32 * 1024 * 1024 else {
            throw APIError(message: "请选择此会话原来导出的 ZIP。")
        }
        let _: ArchiveReceipt = try await model.request(path + "/archives/" + record.id, method: "PUT",
                                                        body: Data(contentsOf: url), timeout: 60)
    }
}
