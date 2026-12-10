import SwiftUI
import AppKit
import UniformTypeIdentifiers

struct ComposerCursorRequest: Equatable {
    let id: Int
    let text: String
    let location: Int
}

struct ComposerKeyHandlers {
    var isActive: Bool
    var onMoveUp: () -> Bool
    var onMoveDown: () -> Bool
    var onConfirm: () -> Bool
    var onEscape: () -> Bool
}

/// Retain a plain native editor while intercepting image paste/drop before it
/// can turn file URLs into message text. Ordinary text paste remains native.
struct ImageComposerEditor: NSViewRepresentable {
    static let minimumHeight: CGFloat = 54
    static let maximumHeight: CGFloat = 200

    @Binding var text: String
    @Binding var hasPendingInput: Bool
    let enabled: Bool
    var recipientName = "SAM"
    let focused: (Bool) -> Void
    let receive: (NSPasteboard) -> Bool
    var measuredHeight: Binding<CGFloat>? = nil
    var cursorRequest: ComposerCursorRequest? = nil
    var keyHandlers: ComposerKeyHandlers? = nil
    var onSelectionChange: ((String, NSRange, Bool) -> Void)? = nil

    func makeCoordinator() -> Coordinator { Coordinator(self) }
    func makeNSView(context: Context) -> NSScrollView {
        let scroll = NSScrollView()
        scroll.drawsBackground = false; scroll.hasVerticalScroller = false
        scroll.autohidesScrollers = true
        let editor = makeEditor(coordinator: context.coordinator, isEnabled: context.environment.isEnabled)
        scroll.documentView = editor
        context.coordinator.scrollView = scroll
        context.coordinator.updateHeight(for: editor)
        return scroll
    }

    func makeEditor(coordinator: Coordinator, isEnabled: Bool = true) -> ImagePasteTextView {
        let editor = ImagePasteTextView()
        editor.isRichText = false; editor.importsGraphics = false
        editor.font = .systemFont(ofSize: 14); editor.textColor = .labelColor
        editor.drawsBackground = false; editor.backgroundColor = .clear
        editor.textContainerInset = .zero; editor.textContainer?.lineFragmentPadding = 5
        editor.isVerticallyResizable = true; editor.isHorizontallyResizable = false
        editor.autoresizingMask = [.width]; editor.textContainer?.widthTracksTextView = true
        editor.allowsUndo = true; editor.delegate = coordinator
        editor.markedInputChanged = { [weak coordinator, weak editor] hasMarkedText in
            coordinator?.updatePendingInput(hasMarkedText)
            if let coordinator, let editor, !coordinator.suppressSelectionCallback {
                coordinator.parent.onSelectionChange?(editor.string, editor.selectedRange(), hasMarkedText)
            }
        }
        editor.registerForDraggedTypes([.fileURL, .png, .tiff, NSPasteboard.PasteboardType(UTType.jpeg.identifier),
                                        NSPasteboard.PasteboardType(UTType.webP.identifier)])
        updateEditor(editor, coordinator: coordinator, isEnabled: isEnabled)
        return editor
    }
    func updateNSView(_ scroll: NSScrollView, context: Context) {
        guard let editor = scroll.documentView as? ImagePasteTextView else { return }
        context.coordinator.scrollView = scroll
        updateEditor(editor, coordinator: context.coordinator, isEnabled: context.environment.isEnabled)
        context.coordinator.updateHeight(for: editor)
    }

    func updateEditor(_ editor: ImagePasteTextView, coordinator: Coordinator, isEnabled: Bool = true) {
        coordinator.parent = self
        let label = "给 \(recipientName) 的消息"
        if editor.accessibilityLabel() != label { editor.setAccessibilityLabel(label) }
        editor.receive = receive; editor.focused = focused
        editor.keyHandlers = keyHandlers
        let editable = enabled && isEnabled
        if editor.isEditable != editable { editor.isEditable = editable }
        if editor.isSelectable != editable { editor.isSelectable = editable }
        if let request = cursorRequest, coordinator.appliedCursorRequestID != request.id {
            coordinator.appliedCursorRequestID = request.id
            if !editor.hasMarkedText() {
                coordinator.suppressSelectionCallback = true
                if editor.string != request.text {
                    editor.string = request.text
                }
                let clamped = min(max(0, request.location), (editor.string as NSString).length)
                let range = NSRange(location: clamped, length: 0)
                if editor.selectedRange() != range {
                    editor.setSelectedRange(range)
                }
                editor.scrollRangeToVisible(range)
                coordinator.suppressSelectionCallback = false
                coordinator.updateHeight(for: editor)
                if editable, let window = editor.window, window.firstResponder !== editor {
                    window.makeFirstResponder(editor)
                }
            }
        }
        // AppKit owns provisional text until the input method commits or cancels it.
        if !editor.hasMarkedText(), editor.string != text {
            coordinator.suppressSelectionCallback = true
            editor.string = text
            let end = (text as NSString).length
            editor.setSelectedRange(NSRange(location: end, length: 0))
            coordinator.suppressSelectionCallback = false
            coordinator.updateHeight(for: editor)
        }
    }
    final class Coordinator: NSObject, NSTextViewDelegate {
        var parent: ImageComposerEditor
        weak var scrollView: NSScrollView?
        var appliedCursorRequestID: Int?
        var suppressSelectionCallback = false
        init(_ parent: ImageComposerEditor) { self.parent = parent }
        func textDidChange(_ notification: Notification) {
            guard let editor = notification.object as? NSTextView else { return }
            updateHeight(for: editor)
            let marked = editor.hasMarkedText()
            if !marked {
                if parent.text != editor.string { parent.text = editor.string }
                updatePendingInput(false)
            }
            if !suppressSelectionCallback {
                parent.onSelectionChange?(editor.string, editor.selectedRange(), marked)
            }
        }

        func textViewDidChangeSelection(_ notification: Notification) {
            guard !suppressSelectionCallback, let editor = notification.object as? NSTextView else { return }
            parent.onSelectionChange?(editor.string, editor.selectedRange(), editor.hasMarkedText())
        }

        func updatePendingInput(_ pending: Bool) {
            if parent.hasPendingInput != pending { parent.hasPendingInput = pending }
        }

        func updateHeight(for editor: NSTextView) {
            guard let binding = parent.measuredHeight,
                  let container = editor.textContainer,
                  let layoutManager = editor.layoutManager else { return }
            layoutManager.ensureLayout(for: container)
            let used = ceil(layoutManager.usedRect(for: container).height) + 12
            let clamped = min(max(used, ImageComposerEditor.minimumHeight), ImageComposerEditor.maximumHeight)
            let needsScroll = used > ImageComposerEditor.maximumHeight
            if let scroll = scrollView, scroll.hasVerticalScroller != needsScroll {
                scroll.hasVerticalScroller = needsScroll
            }
            if abs(binding.wrappedValue - clamped) > 1 {
                DispatchQueue.main.async {
                    if abs(binding.wrappedValue - clamped) > 1 { binding.wrappedValue = clamped }
                }
            }
        }
    }
}

final class ImagePasteTextView: NSTextView {
    var receive: ((NSPasteboard) -> Bool)?
    var focused: ((Bool) -> Void)?
    var markedInputChanged: ((Bool) -> Void)?
    var keyHandlers: ComposerKeyHandlers?

    override func setMarkedText(_ string: Any, selectedRange: NSRange, replacementRange: NSRange) {
        super.setMarkedText(string, selectedRange: selectedRange, replacementRange: replacementRange)
        markedInputChanged?(hasMarkedText())
    }

    override func unmarkText() {
        super.unmarkText()
        markedInputChanged?(hasMarkedText())
    }

    override func doCommand(by selector: Selector) {
        if !hasMarkedText(), let handlers = keyHandlers, handlers.isActive {
            let flags = NSApp.currentEvent?.modifierFlags.intersection(.deviceIndependentFlagsMask) ?? []
            let hasShortcutModifier = flags.contains(.command) || flags.contains(.control) || flags.contains(.option)
            if !hasShortcutModifier {
                switch selector {
                case #selector(NSResponder.moveUp(_:)):
                    if handlers.onMoveUp() { return }
                case #selector(NSResponder.moveDown(_:)):
                    if handlers.onMoveDown() { return }
                case #selector(NSResponder.insertNewline(_:)),
                     #selector(NSResponder.insertNewlineIgnoringFieldEditor(_:)):
                    if !flags.contains(.shift), handlers.onConfirm() { return }
                case #selector(NSResponder.insertTab(_:)):
                    if !flags.contains(.shift), handlers.onConfirm() { return }
                case #selector(NSResponder.cancelOperation(_:)):
                    if handlers.onEscape() { return }
                default:
                    break
                }
            }
        }
        super.doCommand(by: selector)
    }

    override func paste(_ sender: Any?) {
        guard isEditable else { return }
        if receive?(NSPasteboard.general) != true { super.paste(sender) }
    }
    override func becomeFirstResponder() -> Bool {
        let result = super.becomeFirstResponder(); if result { focused?(true) }; return result
    }
    override func resignFirstResponder() -> Bool {
        let result = super.resignFirstResponder(); if result { focused?(false) }; return result
    }
    override func draggingEntered(_ sender: NSDraggingInfo) -> NSDragOperation {
        guard isEditable else { return [] }
        if ImageInputActions.hasImages(sender.draggingPasteboard) { return .copy }
        return super.draggingEntered(sender)
    }
    override func performDragOperation(_ sender: NSDraggingInfo) -> Bool {
        guard isEditable else { return false }
        if receive?(sender.draggingPasteboard) == true { return true }
        return super.performDragOperation(sender)
    }
}

@MainActor
enum ImageInputActions {
    static let pasteTypes: [NSPasteboard.PasteboardType] = [.fileURL, .png,
        NSPasteboard.PasteboardType(UTType.jpeg.identifier), NSPasteboard.PasteboardType(UTType.webP.identifier), .tiff]

    static func hasImages(_ pasteboard: NSPasteboard) -> Bool { pasteboard.availableType(from: pasteTypes) != nil }

    static func paste(_ pasteboard: NSPasteboard, model: DesktopModel, key: String) -> Bool {
        guard hasImages(pasteboard) else { return false }
        if let urls = pasteboard.readObjects(forClasses: [NSURL.self], options: [.urlReadingFileURLsOnly: true]) as? [URL], !urls.isEmpty {
            for url in urls { model.addImageFile(url, to: key) }
            return true
        }
        for type in pasteTypes where type != .fileURL {
            if let bytes = pasteboard.data(forType: type) {
                model.addImageData(bytes, filename: "粘贴的图片", to: key, clipboard: true)
                return true
            }
        }
        model.error = "无法读取剪贴板中的图片，请保存为 JPEG、PNG 或 WebP 后选择。"
        return true
    }

    static func choose(model: DesktopModel, key: String) {
        let panel = NSOpenPanel()
        panel.title = "添加图片"; panel.prompt = "添加"
        panel.allowedContentTypes = [.jpeg, .png, .webP]
        panel.allowsMultipleSelection = true; panel.canChooseDirectories = false
        panel.message = "最多 4 张，每张不超过 10 MiB / 1600 万像素，总计不超过 20 MiB。"
        panel.begin { response in
            guard response == .OK else { return }
            Task { @MainActor in for url in panel.urls { model.addImageFile(url, to: key) } }
        }
    }

    static func drop(_ providers: [NSItemProvider], model: DesktopModel, key: String) -> Bool {
        let accepted = providers.filter { $0.hasItemConformingToTypeIdentifier(UTType.fileURL.identifier) || $0.hasItemConformingToTypeIdentifier(UTType.image.identifier) }
        guard !accepted.isEmpty else { return false }
        guard model.importingImages[key] == nil else { return false }
        let importID = UUID()
        model.importingImages[key] = importID
        Task { @MainActor in
            defer { if model.importingImages[key] == importID { model.importingImages.removeValue(forKey: key) } }
            // Await in visual order, independent of provider loading speed.
            for provider in accepted.prefix(ImageInputLimits.count + 1) {
                do {
                    if provider.hasItemConformingToTypeIdentifier(UTType.fileURL.identifier) {
                        let data = try await load(provider, type: UTType.fileURL.identifier)
                        guard model.importingImages[key] == importID else { return }
                        guard let url = URL(dataRepresentation: data, relativeTo: nil), url.isFileURL else { throw APIError(message: "请拖入本地图片文件。") }
                        model.addImageFile(url, to: key)
                    } else {
                        let type = [UTType.png, .jpeg, .webP, .tiff].first { provider.hasItemConformingToTypeIdentifier($0.identifier) }
                        guard let type else { throw APIError(message: "请先转换为静态 JPEG、PNG 或 WebP。") }
                        let bytes = try await load(provider, type: type.identifier)
                        guard model.importingImages[key] == importID else { return }
                        model.addImageData(bytes, filename: "拖入的图片", to: key, clipboard: true)
                    }
                } catch { model.error = "无法添加这张图片，请保存为静态 JPEG、PNG 或 WebP 后重试。" }
            }
        }
        return true
    }

    private static func load(_ provider: NSItemProvider, type: String) async throws -> Data {
        try await withCheckedThrowingContinuation { continuation in
            provider.loadDataRepresentation(forTypeIdentifier: type) { data, error in
                if let data { continuation.resume(returning: data) }
                else { continuation.resume(throwing: error ?? APIError(message: "图片数据不可用。")) }
            }
        }
    }
}

struct DraftImageStrip: View {
    @EnvironmentObject var model: DesktopModel
    let draftKey: String
    var body: some View {
        ScrollView(.horizontal) {
            HStack(alignment: .top, spacing: 10) {
                ForEach(model.imageDrafts[draftKey] ?? []) { image in
                    VStack(alignment: .leading, spacing: 5) {
                        ZStack(alignment: .topTrailing) {
                            if let preview = NSImage(data: image.thumbnail) {
                                Image(nsImage: preview).resizable().scaledToFill().frame(width: 112, height: 76).clipped()
                            }
                            Button { model.removeImage(image.id, from: draftKey) } label: {
                                Image(systemName: "xmark.circle.fill").symbolRenderingMode(.palette).foregroundStyle(.white, .black.opacity(0.65))
                            }.buttonStyle(.plain).padding(4).disabled(model.isSending(draftKey))
                                .help("移除图片").accessibilityLabel("移除\(image.filename)")
                        }.frame(width: 112, height: 76)
                            .workspaceGlass(in: RoundedRectangle(cornerRadius: 8))
                            .clipShape(RoundedRectangle(cornerRadius: 8))
                        Text(image.filename).lineLimit(1).font(.caption2).frame(width: 112, alignment: .leading)
                        status(image)
                    }.frame(width: 112)
                }
            }.padding(.vertical, 2)
        }.scrollIndicators(.hidden)
    }

    @ViewBuilder private func status(_ image: DraftImage) -> some View {
        switch image.state {
        case .pending: Text("待上传").foregroundStyle(.secondary).font(.caption2)
        case .uploading(let fraction):
            VStack(alignment: .leading, spacing: 3) {
                ProgressView(value: fraction).progressViewStyle(.linear)
                Text(fraction < 1 ? "上传 \(Int(fraction * 100))%" : "正在校验…").font(.caption2).foregroundStyle(.secondary)
            }.accessibilityLabel("图片上传进度 \(Int(fraction * 100))%")
        case .ready: Label("已上传", systemImage: "checkmark").font(.caption2).foregroundStyle(.secondary)
        case .failed(let message):
            HStack(spacing: 5) {
                Text("上传失败").foregroundStyle(.orange)
                Button("重试") { model.retryImage(image.id, for: draftKey) }.buttonStyle(.plain).disabled(model.isSending(draftKey))
            }.font(.caption2).help(message)
        }
    }
}

enum HistoryImageSource {
    case attachment(ImageAttachment, conversationID: String)
    case savedFile(URL)

    static func savedImageURL(_ path: String) -> URL? {
        guard path.hasPrefix("/") else { return nil }
        let url = URL(fileURLWithPath: path)
        return ["jpg", "jpeg", "png", "webp"].contains(url.pathExtension.lowercased()) ? url : nil
    }

    var loadKey: String {
        switch self {
        case let .attachment(image, conversationID): return "\(conversationID):\(image.id):\(image.status)"
        case let .savedFile(url): return url.absoluteString
        }
    }

    var dimensions: String? {
        guard case let .attachment(image, _) = self else { return nil }
        return "\(image.width) × \(image.height)"
    }

    @MainActor func data(using model: DesktopModel, original: Bool = false) async throws -> Data {
        switch self {
        case let .attachment(image, conversationID):
            return try await model.imageData(image, cid: conversationID, original: original)
        case let .savedFile(url):
            return try await Task.detached(priority: .utility) {
                let values = try? url.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey])
                guard values?.isRegularFile == true, values?.isSymbolicLink == false,
                      let handle = try? FileHandle(forReadingFrom: url) else {
                    throw AttachmentLoadError(message: "本地图片已不可用。", retryable: false)
                }
                defer { try? handle.close() }
                guard let input = try handle.read(upToCount: ImageInputLimits.fileBytes + 1),
                      let image = try? ImageInputLimits.prepare(input, filename: url.lastPathComponent) else {
                    throw AttachmentLoadError(message: "无法读取此图片。", retryable: false)
                }
                return original ? image.data : image.thumbnail
            }.value
        }
    }
}

struct MessageImageStrip: View {
    let sources: [HistoryImageSource]
    var body: some View {
        ScrollView(.horizontal) {
            HStack(alignment: .top, spacing: 12) {
                ForEach(Array(sources.enumerated()), id: \.offset) { index, source in
                    HistoryImage(source: source, label: "图片 \(index + 1)")
                }
            }
        }.scrollIndicators(.hidden)
    }
}

struct HistoryImage: View {
    @EnvironmentObject var model: DesktopModel
    @EnvironmentObject private var panels: WorkspacePanels
    let source: HistoryImageSource
    let label: String
    @State private var image: NSImage?
    @State private var failure: String?
    @State private var retryable = true
    @State private var attempt = 0
    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            ZStack {
                if let image {
                    Button {
                        panels.present { close in OriginalImageView(source: source, close: close) }
                    } label: {
                        Image(nsImage: image).resizable().scaledToFit().frame(width: 154, height: 112)
                    }.buttonStyle(.plain).help("查看原图").accessibilityLabel("查看\(label)原图")
                } else if let failure {
                    VStack(spacing: 6) {
                        Image(systemName: retryable ? "exclamationmark.triangle" : "photo.badge.exclamationmark")
                        Text(failure).font(.caption2).multilineTextAlignment(.center)
                        if retryable { Button("重试") { attempt += 1 }.buttonStyle(.plain).font(.caption) }
                    }.foregroundStyle(.secondary).padding(8)
                } else { ProgressView().controlSize(.small) }
            }.frame(width: 154, height: 112)
                .workspaceGlass(in: RoundedRectangle(cornerRadius: 10))
                .clipShape(RoundedRectangle(cornerRadius: 10))
            Text(source.dimensions.map { "\(label) · \($0)" } ?? label).font(.caption2).foregroundStyle(.secondary)
        }.task(id: "\(source.loadKey):\(attempt)") { await load() }
    }
    private func load() async {
        image = nil; failure = nil
        do {
            let bytes = try await source.data(using: model)
            guard !Task.isCancelled else { return }
            guard let decoded = NSImage(data: bytes) else { throw AttachmentLoadError(message: "图片无法解码。", retryable: false) }
            image = decoded
        } catch {
            guard !Task.isCancelled else { return }
            failure = (error as? AttachmentLoadError)?.message ?? "图片加载失败"
            retryable = (error as? AttachmentLoadError)?.retryable ?? true
        }
    }
}

struct OriginalImageView: View {
    @EnvironmentObject var model: DesktopModel
    let source: HistoryImageSource
    let close: () -> Void
    @State private var image: NSImage?
    @State private var failure: String?
    @State private var retryable = true
    @State private var attempt = 0

    init(source: HistoryImageSource, close: @escaping () -> Void) {
        self.source = source
        self.close = close
    }

    var body: some View {
        VStack(spacing: 16) {
            HStack {
                Text("原图").font(.headline)
                if let dimensions = source.dimensions {
                    Text(dimensions).font(.caption).foregroundStyle(.secondary)
                }
                Spacer(); Button("完成", action: close).buttonStyle(.plain).keyboardShortcut(.cancelAction)
            }
            if let image { Image(nsImage: image).resizable().scaledToFit().frame(maxWidth: .infinity, maxHeight: .infinity) }
            else if let failure {
                Spacer(); Text(failure).foregroundStyle(.secondary)
                if retryable { Button("重新加载") { attempt += 1 } }
                Spacer()
            } else { Spacer(); ProgressView("加载原图…"); Spacer() }
        }.padding(20).frame(width: 760, height: 560)
            .task(id: attempt) {
                failure = nil
                do {
                    let bytes = try await source.data(using: model, original: true)
                    guard !Task.isCancelled else { return }
                    guard let decoded = NSImage(data: bytes) else { throw AttachmentLoadError(message: "原图无法解码。", retryable: false) }
                    image = decoded
                } catch {
                    guard !Task.isCancelled else { return }
                    failure = (error as? AttachmentLoadError)?.message ?? "原图加载失败"
                    retryable = (error as? AttachmentLoadError)?.retryable ?? true
                }
            }
    }
}
