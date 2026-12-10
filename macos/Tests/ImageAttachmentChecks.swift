import Foundation
import AppKit
import ImageIO
import SwiftUI
import UniformTypeIdentifiers

final class AttachmentProtocol: URLProtocol {
    static var handler: (URLRequest) -> (Int, Data, String) = { _ in (500, Data(), "application/json") }
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        let (status, data, mime) = Self.handler(request)
        client?.urlProtocol(self, didReceive: HTTPURLResponse(url: request.url!, statusCode: status,
            httpVersion: nil, headerFields: ["Content-Type": mime])!, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: data)
        client?.urlProtocolDidFinishLoading(self)
    }
    override func stopLoading() {}
}

@main
struct ImageAttachmentChecks {
    @MainActor static func main() async throws {
        _ = NSApplication.shared
        let checks = ImageAttachmentChecks()
        try checks.testLegacyAndImageHistory()
        try checks.testByteValidationAndClipboardConversion()
        try checks.testDraftCountAndTotalLimit()
        try checks.testImagePasteDoesNotReplaceTextPaste()
        checks.testComposerPreservesMarkedInputAcrossRefresh()
        try await checks.testDelayedDropKeepsOrderAndBlocksEarlySend()
        await checks.testCapabilitiesFailClosed()
        try await checks.testUploadRetryUsesSameKeyAndConversation()
        try await checks.testSendRetryKeepsMessageKeyAndImageOrder()
        try await checks.testAuthorizedImageFetchAndExpiredState()
        try await checks.testSavedHistoryImageUsesThumbnailAndOriginal()
        try await checks.testNewConversationTransfersDraftWithoutUploadingEarly()
        print("12 image attachment and composer checks passed")
    }

    func picture(width: Int = 3, height: Int = 2, type: UTType = .png, frames: Int = 1) -> Data {
        let context = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8,
            bytesPerRow: width * 4, space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
        context.setFillColor(CGColor(red: 0.8, green: 0.1, blue: 0.2, alpha: 1))
        context.fill(CGRect(x: 0, y: 0, width: width, height: height))
        let image = context.makeImage()!
        let data = NSMutableData()
        let destination = CGImageDestinationCreateWithData(data, type.identifier as CFString, frames, nil)!
        for _ in 0..<frames { CGImageDestinationAddImage(destination, image, nil) }
        precondition(CGImageDestinationFinalize(destination))
        return data as Data
    }

    func attachment(_ id: String = "image-A", status: String = "ready", preview: String? = nil) -> ImageAttachment {
        ImageAttachment(attachment_id: id, mime_type: "image/png", size: 100, width: 3, height: 2,
                        status: status, preview_url: preview)
    }

    @MainActor func testSavedHistoryImageUsesThumbnailAndOriginal() async throws {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let url = folder.appendingPathComponent("saved.jpg")
        let original = picture(width: 540, height: 360, type: .jpeg)
        try original.write(to: url)
        precondition(HistoryImageSource.savedImageURL(url.path) == url)
        precondition(HistoryImageSource.savedImageURL("https://example.test/saved.jpg") == nil)
        let model = model()
        let source = HistoryImageSource.savedFile(url)
        let preview = try await source.data(using: model)
        let fullSize = try await source.data(using: model, original: true)
        let decoded = CGImageSourceCreateWithData(preview as CFData, nil)!
        precondition(CGImageSourceCreateImageAtIndex(decoded, 0, nil)?.width == 360)
        precondition(fullSize == original)
        try FileManager.default.removeItem(at: url)
        do {
            _ = try await source.data(using: model)
            preconditionFailure("Missing legacy image was accepted")
        } catch let error as AttachmentLoadError {
            precondition(!error.retryable)
        }
    }

    @MainActor func model() -> DesktopModel {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [AttachmentProtocol.self]
        let model = DesktopModel()
        model.transport = URLSession(configuration: configuration)
        model.imageTransport = URLSession(configuration: configuration)
        model.connected = true; model.imageAttachmentsAvailable = true
        return model
    }

    func defaultResponse(_ request: URLRequest) -> (Int, Data, String) {
        let text: String
        switch request.url!.path {
        case "/capabilities": text = #"{"features":["image_attachments"]}"#
        case "/conversations": text = "[]"
        case "/activity": text = #"{"execution":null}"#
        case "/bridge": text = #"{"running":false,"pid":null}"#
        default: text = "{}"
        }
        return (200, Data(text.utf8), "application/json")
    }

    func body(_ request: URLRequest) -> Data {
        if let data = request.httpBody { return data }
        guard let stream = request.httpBodyStream else { return Data() }
        stream.open(); defer { stream.close() }
        var data = Data(); var buffer = [UInt8](repeating: 0, count: 4096)
        while stream.hasBytesAvailable {
            let count = stream.read(&buffer, maxLength: buffer.count)
            if count <= 0 { break }; data.append(buffer, count: count)
        }
        return data
    }

    func testLegacyAndImageHistory() throws {
        let legacy = #"{"id":1,"role":"user","sender_id":"u","sender_name":"U","corp_id":"","text":"old","files":[],"status":"saved","created_at":1}"#
        let old = try JSONDecoder().decode(ChatMessage.self, from: Data(legacy.utf8))
        precondition(old.attachments == nil && old.text == "old")
        var json = try JSONSerialization.jsonObject(with: Data(legacy.utf8)) as! [String: Any]
        json["attachments"] = [try JSONSerialization.jsonObject(with: JSONEncoder().encode(attachment()))]
        let new = try JSONDecoder().decode(ChatMessage.self, from: JSONSerialization.data(withJSONObject: json))
        precondition(new.attachments?.first?.attachment_id == "image-A")
        precondition(attachment(status: "expired").available == false)
    }

    func testByteValidationAndClipboardConversion() throws {
        let png = try ImageInputLimits.prepare(picture(), filename: "image.png")
        precondition(png.mimeType == "image/png" && png.width == 3 && png.height == 2 && !png.thumbnail.isEmpty)
        let jpeg = try ImageInputLimits.prepare(picture(type: .jpeg), filename: "test.jpg")
        precondition(jpeg.mimeType == "image/jpeg")
        let webp = Data(base64Encoded: "UklGRhwAAABXRUJQVlA4TA8AAAAvAkAAAAcQ/Y/+ByKi/wEA")!
        let animatedWebP = Data(base64Encoded: "UklGRoQAAABXRUJQVlA4WAoAAAACAAAAAgAAAQAAQU5JTQYAAAAAAAAAAABBTk1GKAAAAAAAAAAAAAIAAAEAAGQAAAJWUDhMDwAAAC8CQAAABxD9j/4HIqL/AQBBTk1GKAAAAAAAAAAAAAIAAAEAAGQAAABWUDhMDwAAAC8CQAAABxDR//4HIqL/AQA=")!
        let decodedWebP = try ImageInputLimits.prepare(webp, filename: "test.webp")
        precondition(decodedWebP.mimeType == "image/webp")
        do { _ = try ImageInputLimits.prepare(animatedWebP, filename: "animated.webp"); preconditionFailure("Animated WebP accepted") }
        catch {}
        let tiff = picture(type: .tiff)
        let converted = try ImageInputLimits.prepare(tiff, filename: "clipboard", clipboard: true)
        precondition(converted.mimeType == "image/png" && converted.filename.hasSuffix(".png"))
        do { _ = try ImageInputLimits.prepare(picture(), filename: "not-a-jpeg.jpg"); preconditionFailure("Mislabeled file accepted") }
        catch { precondition(error.localizedDescription.contains("扩展名")) }
        for invalid in [Data("not an image".utf8), tiff, picture(type: .gif, frames: 2),
                        picture(width: 4001, height: 4000), Data(repeating: 0, count: ImageInputLimits.fileBytes + 1)] {
            do { _ = try ImageInputLimits.prepare(invalid, filename: "image.png"); preconditionFailure("Invalid image accepted") }
            catch {}
        }
    }

    @MainActor func testDraftCountAndTotalLimit() throws {
        let model = model(); let data = picture()
        for _ in 0..<5 { model.addImageData(data, filename: "sample.png", to: "new") }
        precondition(model.imageDrafts["new"]?.count == 4)
        precondition(model.error?.contains("4") == true)
        let seed = DraftImage(id: UUID(), filename: "seed.png", mimeType: "image/png",
            data: Data(repeating: 0, count: ImageInputLimits.totalBytes), thumbnail: data, width: 3, height: 2)
        model.imageDrafts["new"] = [seed]
        model.addImageData(data, filename: "sample.png", to: "new")
        precondition(model.imageDrafts["new"]?.count == 1 && model.error?.contains("20") == true)
        model.removeImage(seed.id, from: "new")
        precondition(model.imageDrafts["new"]?.isEmpty == true)
    }

    @MainActor func testImagePasteDoesNotReplaceTextPaste() throws {
        let model = model()
        let board = NSPasteboard(name: NSPasteboard.Name("sam-image-tests-" + UUID().uuidString))
        defer { board.releaseGlobally() }
        board.setString("ordinary text", forType: .string)
        precondition(!ImageInputActions.paste(board, model: model, key: "new"))
        board.clearContents(); board.setData(picture(type: .tiff), forType: .tiff)
        precondition(ImageInputActions.paste(board, model: model, key: "new"))
        precondition(model.imageDrafts["new"]?.count == 1)
        precondition(model.imageDrafts["new"]?.first?.mimeType == "image/png")
        let file = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".png")
        try picture().write(to: file); defer { try? FileManager.default.removeItem(at: file) }
        board.clearContents(); board.writeObjects([file as NSURL])
        precondition(ImageInputActions.paste(board, model: model, key: "new"))
        precondition(model.imageDrafts["new"]?.count == 2)
    }

    @MainActor func testComposerPreservesMarkedInputAcrossRefresh() {
        var draft = ""
        var pending = false
        var composer = ImageComposerEditor(text: Binding(get: { draft }, set: { draft = $0 }),
            hasPendingInput: Binding(get: { pending }, set: { pending = $0 }),
            enabled: true, focused: { _ in }, receive: { _ in false })
        let coordinator = composer.makeCoordinator()
        let editor = composer.makeEditor(coordinator: coordinator)
        precondition(editor.accessibilityLabel() == "给 SAM 的消息")
        composer.recipientName = "小舟"
        composer.updateEditor(editor, coordinator: coordinator)
        precondition(editor.accessibilityLabel() == "给 小舟 的消息")
        let currentRange = NSRange(location: NSNotFound, length: 0)

        editor.setMarkedText("ni", selectedRange: NSRange(location: 2, length: 0), replacementRange: currentRange)
        precondition(pending && draft.isEmpty)
        composer.updateEditor(editor, coordinator: coordinator)
        precondition(editor.hasMarkedText() && editor.string == "ni")
        precondition(editor.selectedRange() == NSRange(location: 2, length: 0))

        editor.setMarkedText("ni hao", selectedRange: NSRange(location: 6, length: 0), replacementRange: currentRange)
        composer.updateEditor(editor, coordinator: coordinator)
        precondition(pending && draft.isEmpty && editor.string == "ni hao")
        editor.insertText("你好", replacementRange: currentRange)
        precondition(draft == "你好" && !pending)

        editor.setMarkedText("shi", selectedRange: NSRange(location: 3, length: 0), replacementRange: currentRange)
        composer.updateEditor(editor, coordinator: coordinator)
        precondition(pending && draft == "你好" && editor.string == "你好shi")
        editor.setMarkedText("", selectedRange: NSRange(location: 0, length: 0), replacementRange: currentRange)
        precondition(!pending && draft == "你好" && editor.string == draft)

        draft = ""
        composer.updateEditor(editor, coordinator: coordinator)
        precondition(editor.string.isEmpty)
        editor.insertText("abc", replacementRange: currentRange)
        precondition(draft == "abc" && !pending)
    }

    @MainActor func testDelayedDropKeepsOrderAndBlocksEarlySend() async throws {
        let model = model()
        let slow = NSItemProvider(); let fast = NSItemProvider()
        let first = picture(width: 3); let second = picture(width: 4)
        slow.registerDataRepresentation(forTypeIdentifier: UTType.png.identifier, visibility: .all) { completion in
            DispatchQueue.global().asyncAfter(deadline: .now() + 0.08) { completion(first, nil) }
            return nil
        }
        fast.registerDataRepresentation(forTypeIdentifier: UTType.png.identifier, visibility: .all) { completion in
            completion(second, nil); return nil
        }
        precondition(ImageInputActions.drop([slow, fast], model: model, key: "new"))
        precondition(model.importingImages["new"] != nil)
        let early = await model.send("caption", cid: "new")
        precondition(!early)
        for _ in 0..<100 {
            if model.importingImages["new"] == nil { break }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        precondition(model.imageDrafts["new"]?.map(\.width) == [3, 4])
        precondition(model.importingImages["new"] == nil)
    }

    @MainActor func testCapabilitiesFailClosed() async {
        let model = model()
        AttachmentProtocol.handler = { _ in (404, Data(), "application/json") }
        await model.refreshImageCapabilities(); precondition(!model.imageAttachmentsAvailable)
        AttachmentProtocol.handler = defaultResponse
        await model.refreshImageCapabilities(); precondition(model.imageAttachmentsAvailable)
    }

    @MainActor func testUploadRetryUsesSameKeyAndConversation() async throws {
        let model = model()
        var uploads: [String] = []
        AttachmentProtocol.handler = { request in
            if request.url!.path.hasSuffix("/attachments") {
                precondition(request.url!.path == "/conversations/one/attachments")
                precondition(!(request.value(forHTTPHeaderField: "X-Desktop-Token") ?? "").isEmpty)
                uploads.append(String(decoding: body(request), as: UTF8.self))
                return (uploads.count == 1 ? 503 : 201, try! JSONEncoder().encode(attachment()), "application/json")
            }
            return defaultResponse(request)
        }
        model.addImageData(picture(), filename: "/private/name.png", to: "one")
        model.selection = "two"
        for _ in 0..<100 {
            if case .failed = model.imageDrafts["one"]?.first?.state { break }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        guard let image = model.imageDrafts["one"]?.first, case .failed = image.state else { preconditionFailure("Upload should fail") }
        model.retryImage(image.id, for: "one")
        for _ in 0..<100 {
            if model.imageDrafts["one"]?.first?.attachment != nil { break }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        precondition(model.imageDrafts["one"]?.first?.attachment?.attachment_id == "image-A")
        precondition(model.imageDrafts["two"] == nil && uploads.count == 2)
        precondition(uploads.allSatisfy { $0.contains(image.id.uuidString) && !$0.contains("/private/") })
    }

    @MainActor func testSendRetryKeepsMessageKeyAndImageOrder() async throws {
        let model = model()
        var one = try ImageInputLimits.prepare(picture(), filename: "A.png")
        var two = try ImageInputLimits.prepare(picture(), filename: "B.png")
        one.attachment = attachment("A"); one.state = .ready
        two.attachment = attachment("B"); two.state = .ready
        model.imageDrafts["one"] = [two, one]
        var posts: [[String: Any]] = []
        AttachmentProtocol.handler = { request in
            if request.httpMethod == "POST" && request.url!.path.hasSuffix("/messages") {
                posts.append(try! JSONSerialization.jsonObject(with: body(request)) as! [String: Any])
                return (posts.count == 1 ? 503 : 200, Data(#"{"saved":true}"#.utf8), "application/json")
            }
            return defaultResponse(request)
        }
        let failed = await model.send("", cid: "one")
        precondition(!failed)
        precondition(model.imageDrafts["one"]?.count == 2)
        let sent = await model.send("", cid: "one")
        precondition(sent)
        precondition(posts.count == 2 && posts[0]["client_message_id"] as? String == posts[1]["client_message_id"] as? String)
        let parts = posts[1]["parts"] as! [[String: String]]
        precondition(parts.map { $0["attachment_id"]! } == ["B", "A"])
        precondition(posts[1]["text"] as? String == "" && model.imageDrafts["one"]?.isEmpty == true)
    }

    @MainActor func testAuthorizedImageFetchAndExpiredState() async throws {
        let model = model(); let data = picture(); var urls: [URL] = []
        AttachmentProtocol.handler = { request in
            precondition(request.url!.host == "127.0.0.1")
            precondition(!(request.value(forHTTPHeaderField: "X-Desktop-Token") ?? "").isEmpty)
            urls.append(request.url!)
            return (200, data, "image/png")
        }
        let metadata = attachment(preview: "https://untrusted.invalid/steal-token")
        _ = try await model.imageData(metadata, cid: "one")
        _ = try await model.imageData(metadata, cid: "one", original: true)
        precondition(urls.count == 2 && urls[0].query == "mode=preview" && urls[1].query == "mode=original")
        precondition(DesktopModel.imagePath(cid: "one/../../two", aid: "a?secret").contains("%2F"))
        do { _ = try await model.imageData(attachment(status: "expired"), cid: "one"); preconditionFailure("Expired image loaded") }
        catch { precondition((error as? AttachmentLoadError)?.retryable == false) }
        precondition(urls.count == 2)
        AttachmentProtocol.handler = { _ in (410, Data("private path".utf8), "application/json") }
        do { _ = try await model.imageData(metadata, cid: "one"); preconditionFailure("Gone image loaded") }
        catch { precondition((error as? AttachmentLoadError)?.retryable == false && !error.localizedDescription.contains("private")) }
    }

    @MainActor func testNewConversationTransfersDraftWithoutUploadingEarly() async throws {
        let model = model(); var requests = 0
        AttachmentProtocol.handler = { request in
            requests += 1
            precondition(request.url!.path == "/conversations")
            let row = #"{"id":"created","platform":"desktop","chat_id":"chat","title":"new","is_direct":1,"session_id":"","updated_at":1}"#
            return (200, Data(row.utf8), "application/json")
        }
        model.addImageData(picture(), filename: "new.png", to: "new")
        precondition(requests == 0)
        let cid = await model.createConversation(draft: "caption", movingImagesFrom: "new")
        precondition(cid == "created" && model.imageDrafts["new"] == nil)
        precondition(model.imageDrafts["created"]?.count == 1 && requests == 1)
    }
}
