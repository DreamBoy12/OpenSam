import Foundation

final class HistoryProtocol: URLProtocol {
    static var handler: (URLRequest) -> (Int, Data) = { _ in (500, Data()) }
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        let (status, data) = Self.handler(request)
        client?.urlProtocol(self, didReceive: HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: data)
        client?.urlProtocolDidFinishLoading(self)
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
        print("7 history regression checks passed")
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
