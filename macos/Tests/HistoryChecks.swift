import Foundation

final class HistoryProtocol: URLProtocol {
    static var handler: (URLRequest) throws -> (Int, Data) = { _ in (500, Data()) }
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        do {
            let (status, data) = try Self.handler(request)
            if status == 0 { return } // Caller holds the request open to test task cancellation.
            client?.urlProtocol(self, didReceive: HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: data)
            client?.urlProtocolDidFinishLoading(self)
        } catch { client?.urlProtocol(self, didFailWithError: error) }
    }
    override func stopLoading() { }
}

@main
struct HistoryChecks {
    @MainActor static func main() async {
        let tests = HistoryChecks()
        await tests.testBridgeFailureDoesNotHideHistory()
        await tests.testHistoryFailurePreservesAlreadyLoadedRows()
        await tests.testFirstQuietPageRetainsOlderPagination()
        await tests.testConversationFiltersAcrossBridgeVersions()
        tests.testAssistantRenamePreservesHistoricalAndUserIdentity()
        tests.testExecutionStatesAndLegacyHistory()
        tests.testLegacyConversationTitles()
        await tests.testInterruptedPollKeepsLastResult()
        await tests.testWindowTaskCancellation()
        await tests.testDismissalAndRecovery()
        await tests.testMessagesAreScopedToReadAndConversation()
        await tests.testInterruptedSendPreservesDraftAndRetryIdentity()
        tests.testChineseFailureReasons()
        print("13 history and notice regression checks passed")
    }
    @MainActor func model() -> DesktopModel {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [HistoryProtocol.self]
        let model = DesktopModel()
        model.transport = URLSession(configuration: config)
        model.connected = true
        return model
    }
    let conversation = #"[{"id":"local","platform":"desktop","chat_id":"chat","title":"saved conversation","is_direct":1,"session_id":"session","updated_at":1}]"#

    func healthy(_ request: URLRequest) -> (Int, Data) {
        let json: String
        switch request.url!.path {
        case "/capabilities": json = #"{"features":[]}"#
        case "/activity": json = "{}"
        case "/bridge": json = #"{"running":true,"channels":[{"platform":"feishu","state":"online","detail":"","changed_at":1}]}"#
        default: json = "[]"
        }
        return (200, Data(json.utf8))
    }

    @MainActor func testInterruptedPollKeepsLastResult() async {
        let model = model()
        HistoryProtocol.handler = healthy
        await model.refresh()
        model.imageAttachmentsAvailable = true
        model.selection = "local"
        HistoryProtocol.handler = { _ in throw URLError(.cancelled) }
        await model.refreshImageCapabilities()
        await model.refresh()
        await model.loadMessages("local")
        precondition(model.imageAttachmentsAvailable && model.bridge.online)
        precondition(model.chatNotice == nil && model.bridgeError == nil && model.historyError == nil && model.activityError == nil)
    }

    @MainActor func testWindowTaskCancellation() async {
        let model = model()
        let (stream, started) = AsyncStream<Void>.makeStream()
        HistoryProtocol.handler = { request in
            if request.url!.path == "/bridge" {
                started.yield(()); started.finish()
                return (0, Data())
            }
            return healthy(request)
        }
        let poll = Task { await model.refresh() }
        for await _ in stream { break }
        poll.cancel()
        await poll.value
        precondition(model.chatNotice == nil && model.bridgeError == nil)
        HistoryProtocol.handler = healthy
        await model.refresh()
        precondition(model.bridge.online && model.chatNotice == nil)
    }

    @MainActor func testDismissalAndRecovery() async {
        let model = model()
        func failing(_ code: URLError.Code) {
            HistoryProtocol.handler = { request in
                if request.url!.path == "/bridge" { throw URLError(code) }
                return healthy(request)
            }
        }
        failing(.timedOut)
        await model.refresh()
        precondition(model.chatNotice == .failure(.bridge, URLError(.timedOut)))
        model.dismissChatNotice()
        await model.refresh()
        precondition(model.chatNotice == nil && model.bridgeError != nil)
        failing(.cannotConnectToHost)
        await model.refresh()
        precondition(model.chatNotice == .failure(.bridge, URLError(.cannotConnectToHost)))
        model.error = "请选择本地附件。"
        HistoryProtocol.handler = healthy
        await model.refresh()
        precondition(model.bridgeError == nil && model.chatNotice?.detail == "请选择本地附件。")
        model.dismissChatNotice()
        failing(.timedOut)
        await model.refresh()
        precondition(model.chatNotice == .failure(.bridge, URLError(.timedOut)))
        HistoryProtocol.handler = healthy
        await model.refresh()
        precondition(model.chatNotice == nil)
    }

    @MainActor func testMessagesAreScopedToReadAndConversation() async {
        let model = model()
        model.selection = "local"
        HistoryProtocol.handler = { _ in (503, Data(#"{"detail":"upstream unavailable"}"#.utf8)) }
        await model.loadMessages("local", older: true)
        precondition(model.chatNotice?.title == DesktopNotice.Operation.older.rawValue)
        HistoryProtocol.handler = healthy
        await model.loadMessages("local", quietly: true)
        precondition(model.chatNotice?.title == DesktopNotice.Operation.older.rawValue)
        await model.loadMessages("local", older: true)
        precondition(model.chatNotice == nil)
        model.pagedHistoryAvailable = true
        HistoryProtocol.handler = { _ in (499, Data(#"{"detail":"cancelled"}"#.utf8)) }
        await model.loadMessages("local", quietly: true)
        precondition(model.chatNotice?.detail.contains("服务报告这次请求已取消") == true)
        model.dismissChatNotice()
        await model.loadMessages("local", quietly: true)
        precondition(model.chatNotice == nil)
        await model.loadMessages("local")
        precondition(model.chatNotice != nil)
        HistoryProtocol.handler = { _ in (200, Data(#"{"reset":false,"cursor":"a","messages":[]}"#.utf8)) }
        await model.loadMessages("local", quietly: true)
        precondition(model.chatNotice == nil)
        HistoryProtocol.handler = { _ in throw URLError(.timedOut) }
        await model.loadMessages("local")
        model.selection = "other"
        model.activateConversation("other")
        precondition(model.chatNotice == nil)
    }

    @MainActor func testInterruptedSendPreservesDraftAndRetryIdentity() async {
        let model = model()
        model.imageAttachmentsAvailable = true
        model.drafts["local"] = "回执测试"
        var identifiers: [String] = []
        HistoryProtocol.handler = { request in
            if request.httpMethod == "POST" {
                let object: Any
                if let bytes = request.httpBody {
                    object = try JSONSerialization.jsonObject(with: bytes)
                } else {
                    let stream = request.httpBodyStream!
                    stream.open()
                    defer { stream.close() }
                    object = try JSONSerialization.jsonObject(with: stream)
                }
                let body = object as! [String: Any]
                identifiers.append(body["client_message_id"] as! String)
                if identifiers.count == 1 { throw URLError(.cancelled) }
                return (200, Data(#"{"saved":true}"#.utf8))
            }
            return healthy(request)
        }
        let first = await model.send("回执测试", cid: "local")
        precondition(!first && model.drafts["local"] == "回执测试")
        precondition(model.submissionErrors["local"]?.contains("查看消息是否已出现") == true && model.chatNotice == nil)
        let retry = await model.send("回执测试", cid: "local")
        precondition(retry && model.submissionErrors["local"] == nil && model.drafts["local"] == "")
        precondition(identifiers.count == 2 && identifiers[0] == identifiers[1])
    }

    func testChineseFailureReasons() {
        let failed = DesktopNotice.failure(.create, URLError(.cancelled))
        precondition(failed.text.contains("新对话") && failed.detail.contains("刷新左侧对话列表"))
        let auth = DesktopNotice.failure(.bridge, APIError(message: "Forbidden", statusCode: 403))
        precondition(auth.detail.contains("授权") && !auth.detail.contains("Forbidden"))
        let invalid = DesktopNotice.failure(.messages, DecodingError.dataCorrupted(.init(codingPath: [], debugDescription: "debug")))
        precondition(invalid.detail.contains("无法读取的数据") && !invalid.detail.contains("debug"))
        let specific = "单张图片不能超过 10 MiB，请先缩小图片。"
        precondition(DesktopNotice.failure(.attach, APIError(message: specific)).detail == specific)
        precondition(DesktopNotice.failure(.send, APIError(message: "已取消")).detail.contains("查看消息是否已出现"))
    }

    func testLegacyConversationTitles() {
        let legacy = Conversation(id: "c", platform: "feishu", chat_id: "oc_chat", title: "ou_owner",
                                  is_direct: 1, session_id: "", updated_at: 0)
        let named = Conversation(id: "g", platform: "feishu", chat_id: "oc_group", title: "研发群",
                                 is_direct: 0, session_id: "", updated_at: 0)
        precondition(legacy.displayTitle == "私聊会话" && named.displayTitle == "研发群")
    }

    func testExecutionStatesAndLegacyHistory() {
        let fixture = #"{"id":"run","state":"running","started_at":10,"updated_at":12,"ended_at":null,"steps":[{"id":1,"kind":"summary","title":"思考摘要","text":"公开进度","status":"running","updated_at":12}],"has_older_steps":true}"#
        let run = try! JSONDecoder().decode(ExecutionRecord.self, from: Data(fixture.utf8))
        precondition(run.active && run.label == "处理中" && run.has_older_steps)
        precondition(run.elapsed(at: Date(timeIntervalSince1970: 75)) == "1 分 5 秒")
        for (state, label) in [("completed", "已完成"), ("failed", "处理失败"), ("interrupted", "处理已中断")] {
            let data = Data(fixture.replacingOccurrences(of: "\"state\":\"running\"", with: "\"state\":\"\(state)\"").replacingOccurrences(of: "\"ended_at\":null", with: "\"ended_at\":15").utf8)
            let finished = try! JSONDecoder().decode(ExecutionRecord.self, from: data)
            precondition(!finished.active && finished.label == label)
            precondition(finished.elapsed(at: Date(timeIntervalSince1970: 1000)) == "5 秒")
        }
    }

    func testAssistantRenamePreservesHistoricalAndUserIdentity() {
        let fixture = #"[{"id":1,"role":"assistant","sender_id":"assistant","sender_name":"数字分身","corp_id":"","text":"旧消息原文","files":[],"status":"generated","created_at":1},{"id":2,"role":"user","sender_id":"user-1","sender_name":"数字分身","corp_id":"corp","text":"用户同名","files":[],"status":"received","created_at":2},{"id":3,"role":"user","sender_id":"user-2","sender_name":"","corp_id":"corp","text":"匿名联系人","files":[],"status":"received","created_at":3}]"#
        let rows = try! JSONDecoder().decode([ChatMessage].self, from: Data(fixture.utf8))
        precondition(rows[0].author == "SAM")
        precondition(rows[0].sender_name == "数字分身" && rows[0].text == "旧消息原文")
        precondition(rows[0].sender_id == "assistant")
        precondition(rows[1].author == "数字分身" && rows[1].corp_id == "corp")
        precondition(rows[2].author == "用户" && rows[2].sender_id == "user-2")
    }

    @MainActor func testBridgeFailureDoesNotHideHistory() async {
        let model = model()
        let data = Data(conversation.utf8)
        HistoryProtocol.handler = { request in
            request.url!.path == "/conversations" ? (200, data) : (500, Data())
        }
        await model.refresh()
        precondition(model.conversations.count == 1)
        precondition(model.historyLoaded)
        precondition(model.historyError == nil)
        precondition(model.error != nil)
    }

    @MainActor func testHistoryFailurePreservesAlreadyLoadedRows() async {
        let model = model()
        model.conversations = try! JSONDecoder().decode([Conversation].self, from: Data(conversation.utf8))
        model.historyLoaded = true
        HistoryProtocol.handler = { _ in (500, Data()) }
        await model.refresh()
        precondition(model.conversations.count == 1)
        precondition(model.historyError != nil)
    }

    @MainActor func testFirstQuietPageRetainsOlderPagination() async {
        let model = model()
        model.selection = "local"
        let rows: [[String: Any]] = (1...100).map {
            ["id": $0, "role": "user", "sender_id": "test", "sender_name": "Example", "corp_id": "", "text": "fixture", "files": [], "status": "generated", "created_at": 1]
        }
        let data = try! JSONSerialization.data(withJSONObject: rows)
        HistoryProtocol.handler = { _ in (200, data) }
        await model.loadMessages("local", quietly: true)
        precondition(model.messages.count == 100)
        precondition(model.hasOlder)
        await model.loadMessages("local", quietly: true)
        precondition(model.messages.count == 100)
        precondition(model.hasOlder)
    }

    @MainActor func testConversationFiltersAcrossBridgeVersions() async {
        let fixture = #"[{"id":"comment","platform":"feishu","chat_id":"oc_chat","title":"物理","is_direct":0,"session_id":"","updated_at":1}]"#
        for categorized in [false, true] {
            let model = model()
            model.updateListFilter(query: "物理", source: .group)
            HistoryProtocol.handler = { request in
                switch request.url!.path {
                case "/capabilities":
                    let features = categorized ? #"["paged_conversations"]"# : "[]"
                    return (200, Data(#"{"history_contract":"paged-v1","features":\#(features)}"#.utf8))
                case "/conversations" where !categorized:
                    return (200, Data(fixture.utf8))
                case "/conversations/page" where categorized:
                    let query = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?.queryItems ?? []
                    precondition(query.contains(URLQueryItem(name: "source", value: "group")))
                    precondition(!query.contains(where: { $0.name == "separate_document_comments" }))
                    precondition(query.contains(URLQueryItem(name: "q", value: "物理")))
                    return (200, Data(#"{"items":\#(fixture),"has_more":false,"counts":{"all":1,"group":1}}"#.utf8))
                default:
                    return (500, Data())
                }
            }
            await model.refresh()
            precondition(model.pagedHistoryAvailable && model.pagedConversationListAvailable == categorized)
            precondition(model.historyLoaded && model.historyError == nil)
            precondition(model.conversations.count == 1)
            precondition(ConversationSource.group.matches(model.conversations[0]))
            precondition(!ConversationSource.direct.matches(model.conversations[0]))
        }
    }
}
