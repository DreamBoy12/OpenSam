import Foundation

final class ReceptionProtocol: URLProtocol {
    static var handler: (URLRequest) -> (Int, Data, Double) = { _ in (500, Data(), 0) }
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        let (status, data, delay) = Self.handler(request)
        let finish = {
            self.client?.urlProtocol(self, didReceive: HTTPURLResponse(url: self.request.url!, statusCode: status,
                httpVersion: nil, headerFields: ["Content-Type": "application/json"])!, cacheStoragePolicy: .notAllowed)
            self.client?.urlProtocol(self, didLoad: data)
            self.client?.urlProtocolDidFinishLoading(self)
        }
        if delay > 0 { DispatchQueue.global().asyncAfter(deadline: .now() + delay, execute: finish) }
        else { finish() }
    }
    override func stopLoading() {}
}

final class Requests {
    private let lock = NSLock()
    private var values: [URLRequest] = []
    func append(_ request: URLRequest) { lock.lock(); defer { lock.unlock() }; values.append(request) }
    var all: [URLRequest] { lock.lock(); defer { lock.unlock() }; return values }
}

@main struct AsyncReceptionChecks {
    @MainActor static func main() async throws {
        let tests = AsyncReceptionChecks()
        try tests.testIndependentStateDecodingAndLegacyHistory()
        try await tests.testTimeoutReplayUsesSameTextAndImageIdentity()
        try await tests.testAcceptedOverloadIsNotAnUnsentDraft()
        try await tests.testConcurrentChatsKeepDraftsAndResultsInTheirOrigin()
        try await tests.testSameChatDoubleClickMakesOneSubmission()
        try await tests.testMismatchedReceiptKeepsDraftAndStableIdentity()
        try await tests.testHistorySwitchRejectsLateReadAndRestoresOlderPage()
        try await tests.testBackgroundTurnPollingCannotChangeSelectedHistory()
        try await tests.testCancellationIsIdempotentAndNeverOptimistic()
        try await tests.testTaskDetailCannotRegressNewerHistoryOrCrossConversation()
        try await tests.testLegacyCapabilityFallback()
        await tests.testFeishuLocalFollowupKeepsDraftUntilReceipt()
        try await tests.testRefreshRejectsPreviousConnectionScope()
        try await tests.testTurnPollingIsBoundedAndDoesNotBlockHistory()
        try await tests.testSameScopeReconnectPreservesUnknownImageBody()
        try await tests.testDetailCatchesUpOnceAfterHistoryAdvances()
        print("16 asynchronous reception checks passed")
    }

    @MainActor func model(async: Bool = true) -> DesktopModel {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [ReceptionProtocol.self]
        let model = DesktopModel()
        model.transport = URLSession(configuration: configuration)
        model.connected = true
        model.asyncTurnsAvailable = async
        model.imageAttachmentsAvailable = async
        return model
    }
    func data(_ value: Any) -> Data { try! JSONSerialization.data(withJSONObject: value, options: .sortedKeys) }
    func body(_ request: URLRequest) -> [String: Any] {
        if let bytes = request.httpBody { return (try? JSONSerialization.jsonObject(with: bytes)) as? [String: Any] ?? [:] }
        guard let stream = request.httpBodyStream else { return [:] }
        stream.open(); defer { stream.close() }
        var bytes = Data(); var buffer = [UInt8](repeating: 0, count: 4096)
        while stream.hasBytesAvailable {
            let count = stream.read(&buffer, maxLength: buffer.count)
            if count <= 0 { break }; bytes.append(buffer, count: count)
        }
        return (try? JSONSerialization.jsonObject(with: bytes)) as? [String: Any] ?? [:]
    }
    func receipt(cid: String = "one", key: String = "key", status: String = "accepted", turn: String = "turn-one") -> [String: Any] {
        ["conversation_id": cid, "turn_id": turn, "client_message_id": key, "message_key": cid + ":" + key,
         "status": status, "status_url": "/conversations/\(cid)/turns/\(turn)", "result_message_keys": [], "job_ids": [],
         "context_update_id": "", "error_code": "", "updated_at": 1]
    }
    func job(cid: String = "one", status: String = "queued", delivery: String = "not_created", canCancel: Bool = true) -> [String: Any] {
        ["conversation_id": cid, "job_id": "job-one", "status": status, "created_at": 1, "updated_at": 2,
         "progress": [], "result_message_key": "", "result": NSNull(), "delivery_status": delivery,
         "deliveries": [], "can_cancel": canCancel, "context_update_ids": []]
    }
    func row(_ id: Int, text: String = "history") -> [String: Any] {
        ["id": id, "role": "user", "sender_id": "owner", "sender_name": "我", "corp_id": "", "text": text,
         "files": [], "status": "received", "created_at": id]
    }
    func standard(_ request: URLRequest, async: Bool = true) -> (Int, Data, Double) {
        switch request.url!.path {
        case "/capabilities": return (200, data(["features": async ? ["async_turns", "image_attachments", "multiple_activities"] : []]), 0)
        case "/conversations": return (200, data([]), 0)
        case "/activity": return (200, data(["execution": NSNull()]), 0)
        case "/activities": return (200, data(["items": [], "has_more": false]), 0)
        case "/bridge": return (200, data(["running": false, "pid": NSNull()]), 0)
        default: return (404, data(["detail": "not found"]), 0)
        }
    }
    func image(_ aid: String) -> DraftImage {
        var image = DraftImage(id: UUID(), filename: "sample.png", mimeType: "image/png", data: Data([1]), thumbnail: Data([1]), width: 1, height: 1)
        image.attachment = ImageAttachment(attachment_id: aid, mime_type: "image/png", size: 1, width: 1, height: 1, status: "ready")
        image.state = .ready
        return image
    }
    @MainActor func waitFor(_ condition: () -> Bool) async throws {
        for _ in 0..<200 {
            if condition() { return }
            try await Task.sleep(nanoseconds: 2_000_000)
        }
        preconditionFailure("Asynchronous request did not start")
    }

    func testIndependentStateDecodingAndLegacyHistory() throws {
        let old = try JSONDecoder().decode(ChatMessage.self, from: data(row(1)))
        precondition(old.reception == nil && old.jobs == nil)
        var value = row(2)
        value["reception"] = receipt(status: "awaiting_user")
        value["jobs"] = [job(status: "succeeded", delivery: "unknown", canCancel: false)]
        let current = try JSONDecoder().decode(ChatMessage.self, from: data(value))
        precondition(current.reception?.label == "等待你补充" && current.reception?.active == false)
        precondition(current.jobs?.first?.label == "工程已完成")
        precondition(current.jobs?.first?.deliveryLabel == "送达结果未知，未自动重发")
        precondition(current.showsAgentWork)
        value["role"] = "assistant"; value.removeValue(forKey: "reception")
        let resultOnly = try JSONDecoder().decode(ChatMessage.self, from: data(value))
        precondition(resultOnly.showsAgentWork, "A result must expose delivery state even if its source is on an older page")
        precondition(EngineeringTask.deliveryLabel("failed") == "结果送达失败")
        precondition(EngineeringTask.label("unknown-future") == "工程状态待确认")
    }

    @MainActor func testTimeoutReplayUsesSameTextAndImageIdentity() async throws {
        let model = model(); let posts = Requests()
        model.drafts["one"] = "查看第二张图"; model.imageDrafts["one"] = [image("B"), image("A")]
        ReceptionProtocol.handler = { request in
            if request.httpMethod == "POST" {
                posts.append(request)
                if posts.all.count == 1 { return (504, data(["error": "synthetic response lost"]), 0) }
                return (200, data(receipt(key: body(request)["client_message_id"] as! String, status: "answered")), 0)
            }
            return standard(request)
        }
        let first = await model.send("查看第二张图", cid: "one")
        precondition(!first && model.drafts["one"] == "查看第二张图" && model.imageDrafts["one"]?.count == 2)
        let second = await model.send("查看第二张图", cid: "one")
        precondition(second && model.drafts["one"] == "" && model.imageDrafts["one"]?.isEmpty == true)
        let requests = posts.all
        precondition(requests.count == 2 && requests.allSatisfy { $0.url!.path == "/conversations/one/turns" })
        let a = body(requests[0]), b = body(requests[1])
        precondition(a["text"] == nil && Set(a.keys) == ["parts", "client_message_id"])
        precondition(a["client_message_id"] as? String == b["client_message_id"] as? String)
        let parts = b["parts"] as! [[String: String]]
        precondition(parts.map { $0["type"]! } == ["text", "image", "image"])
        precondition(parts.dropFirst().map { $0["attachment_id"]! } == ["B", "A"])
    }

    @MainActor func testAcceptedOverloadIsNotAnUnsentDraft() async throws {
        let model = model(); model.drafts["one"] = "已收到"; let posts = Requests()
        ReceptionProtocol.handler = { request in
            if request.httpMethod == "POST" {
                posts.append(request)
                var saved = receipt(key: body(request)["client_message_id"] as! String)
                saved["accepted"] = true
                if posts.all.count > 1 { saved["status"] = "answered"; return (200, data(saved), 0) }
                return (429, data(saved), 0)
            }
            return standard(request)
        }
        let accepted = await model.send("已收到", cid: "one")
        precondition(accepted && model.drafts["one"] == "")
        precondition(model.turnsByConversation["one"]?["turn-one"]?.status == "accepted")
        precondition(model.acceptedTurnRetries["turn-one"] != nil)
        await model.retryAcceptedTurn(model.turnsByConversation["one"]!["turn-one"]!)
        precondition(posts.all.count == 2 && model.acceptedTurnRetries["turn-one"] == nil)
        precondition(body(posts.all[0])["client_message_id"] as? String == body(posts.all[1])["client_message_id"] as? String)
    }

    @MainActor func testConcurrentChatsKeepDraftsAndResultsInTheirOrigin() async throws {
        let model = model(); let posts = Requests()
        model.selection = "one"; model.drafts["one"] = "旧草稿"; model.drafts["two"] = "另一个问题"
        model.imageDrafts["one"] = [image("A")]; model.imageDrafts["two"] = [image("B")]
        ReceptionProtocol.handler = { request in
            if request.httpMethod == "POST" {
                posts.append(request)
                let cid = request.url!.path.contains("/one/") ? "one" : "two"
                return (202, data(receipt(cid: cid, key: body(request)["client_message_id"] as! String,
                                         status: "answered", turn: "turn-" + cid)), cid == "one" ? 0.08 : 0)
            }
            if request.url!.path == "/conversations/two/messages" { return (200, data([row(2, text: "会话二")]), 0) }
            return standard(request)
        }
        let original = Task { await model.send("旧草稿", cid: "one") }
        try await waitFor { posts.all.count == 1 }
        model.selection = "two"; model.activateConversation("two")
        model.drafts["one"] = "新草稿不能被旧回执清空"
        let other = await model.send("另一个问题", cid: "two")
        let first = await original.value
        precondition(other && first && posts.all.count == 2)
        precondition(model.selection == "two" && model.messages.first?.text == "会话二")
        precondition(model.drafts["one"] == "新草稿不能被旧回执清空" && model.drafts["two"] == "")
        precondition(model.turnsByConversation["one"]?["turn-one"]?.conversation_id == "one")
        precondition(model.turnsByConversation["two"]?["turn-two"]?.conversation_id == "two")
        precondition(model.imageDrafts["one"]?.isEmpty == true && model.imageDrafts["two"]?.isEmpty == true)
    }

    @MainActor func testSameChatDoubleClickMakesOneSubmission() async throws {
        let model = model(); let posts = Requests()
        ReceptionProtocol.handler = { request in
            if request.httpMethod == "POST" {
                posts.append(request)
                return (202, data(receipt(key: body(request)["client_message_id"] as! String, status: "answered")), 0.08)
            }
            return standard(request)
        }
        let first = Task { await model.send("hello", cid: "one") }
        try await waitFor { posts.all.count == 1 }
        let second = await model.send("hello", cid: "one")
        let accepted = await first.value
        precondition(!second && accepted && posts.all.count == 1)
    }

    @MainActor func testMismatchedReceiptKeepsDraftAndStableIdentity() async throws {
        let model = model(); let posts = Requests(); model.drafts["one"] = "原问题"
        ReceptionProtocol.handler = { request in
            if request.httpMethod == "POST" {
                posts.append(request)
                return (202, data(receipt(cid: "other", key: body(request)["client_message_id"] as! String)), 0)
            }
            return standard(request)
        }
        let first = await model.send("原问题", cid: "one")
        let second = await model.send("原问题", cid: "one")
        precondition(!first && !second && model.drafts["one"] == "原问题" && model.turnsByConversation.isEmpty)
        precondition(body(posts.all[0])["client_message_id"] as? String == body(posts.all[1])["client_message_id"] as? String)
    }

    @MainActor func testHistorySwitchRejectsLateReadAndRestoresOlderPage() async throws {
        let model = model(); let reads = Requests()
        model.selection = "one"
        model.messages = try JSONDecoder().decode([ChatMessage].self, from: data((1...130).map { row($0) }))
        model.loadedConversation = "one"; model.hasOlder = true
        model.followLatestByConversation["one"] = false; model.scrollAnchors["one"] = 20
        ReceptionProtocol.handler = { request in
            reads.append(request)
            return (200, data([row(request.url!.path.contains("/one/") ? 999 : 200)]), request.url!.path.contains("/one/") ? 0.08 : 0)
        }
        let oldRead = Task { await model.loadMessages("one", quietly: true) }
        try await waitFor { reads.all.count == 1 }
        model.selection = "two"; model.activateConversation("two")
        await model.loadMessages("two")
        await oldRead.value
        precondition(model.messages.map(\.id) == [200] && model.loadedConversation == "two")
        model.selection = "one"; model.activateConversation("one")
        precondition(model.messages.count == 130 && model.messages.first?.id == 1 && model.hasOlder)
        precondition(model.scrollAnchors["one"] == 20 && model.followLatestByConversation["one"] == false)
    }

    @MainActor func testBackgroundTurnPollingCannotChangeSelectedHistory() async throws {
        let model = model()
        let pending = try JSONDecoder().decode(ReceptionTurn.self, from: data(receipt()))
        model.turnsByConversation["one"] = [pending.turn_id: pending]
        model.selection = "two"; model.loadedConversation = "two"
        model.messages = try JSONDecoder().decode([ChatMessage].self, from: data([row(2)]))
        ReceptionProtocol.handler = { request in
            precondition(request.url!.path == "/conversations/one/turns/turn-one")
            return (200, data(receipt(status: "answered")), 0)
        }
        await model.refreshTurns()
        precondition(model.turnsByConversation["one"]?["turn-one"]?.status == "answered")
        precondition(model.messages.map(\.id) == [2] && model.selection == "two")
    }

    @MainActor func testCancellationIsIdempotentAndNeverOptimistic() async throws {
        let model = model(); let posts = Requests()
        let queued = try JSONDecoder().decode(EngineeringTask.self, from: data(job()))
        model.tasksByConversation["one"] = [queued.job_id: queued]
        ReceptionProtocol.handler = { request in
            posts.append(request)
            if posts.all.count == 1 { return (409, data(["detail": "already running"]), 0) }
            return (200, data(job(status: "cancelled", delivery: "sent", canCancel: false)), 0)
        }
        await model.cancelTask(queued)
        precondition(model.tasksByConversation["one"]?[queued.job_id]?.status == "queued")
        precondition(model.submissionErrors["one"] != nil)
        await model.cancelTask(queued)
        precondition(model.tasksByConversation["one"]?[queued.job_id]?.status == "cancelled")
        precondition(posts.all.allSatisfy { $0.url!.path == "/conversations/one/tasks/job-one/cancel" })
        precondition(body(posts.all[0])["request_id"] as? String == body(posts.all[1])["request_id"] as? String)
    }

    @MainActor func testLegacyCapabilityFallback() async throws {
        let model = model(async: false); let posts = Requests()
        ReceptionProtocol.handler = { request in
            if request.httpMethod == "POST" {
                posts.append(request)
                return (200, data(["saved": true]), 0)
            }
            return standard(request, async: false)
        }
        await model.refreshImageCapabilities()
        let saved = await model.send("old mode", cid: "one")
        precondition(saved && !model.asyncTurnsAvailable && !model.imageAttachmentsAvailable)
        precondition(posts.all.count == 1 && posts.all[0].url!.path == "/conversations/one/messages")
        precondition(body(posts.all[0]).count == 1 && body(posts.all[0])["text"] as? String == "old mode")
        precondition(posts.all[0].timeoutInterval == 660)
    }

    @MainActor func testFeishuLocalFollowupKeepsDraftUntilReceipt() async {
        let model = model(async: false)
        let posts = Requests()
        let cid = "comment"
        let prompt = "这一处引用怎么理解"
        let item: [String: Any] = ["id": cid, "platform": "feishu", "chat_id": "comment:doc:thread",
            "title": "示例文档", "is_direct": 0, "session_id": "", "updated_at": 1]
        model.conversations = try! JSONDecoder().decode([Conversation].self, from: data([item]))
        model.selection = cid
        model.drafts[cid] = prompt
        var savedRow = row(1, text: prompt)
        savedRow["sender_id"] = "local-owner"
        savedRow["execution"] = ["id": "run", "state": "running", "started_at": 1,
            "updated_at": 1, "ended_at": NSNull(), "has_older_steps": false,
            "steps": [["id": 1, "item_key": "local-followup-queue", "kind": "status",
                       "title": "已保存", "text": "", "status": "running", "updated_at": 1]]]
        let history = data([savedRow])
        ReceptionProtocol.handler = { request in
            switch request.url!.path {
            case "/capabilities": return (200, data(["features": ["feishu_local_followups"]]), 0)
            case "/conversations": return (200, data([item]), 0)
            case "/conversations/comment/messages" where request.httpMethod == "POST":
                posts.append(request)
                if posts.all.count == 1 { return (409, data(["detail": "上一条续问正在处理"]), 0) }
                return (202, data(["saved": true]), 0)
            case "/conversations/comment/messages": return (200, posts.all.count > 1 ? history : data([]), 0)
            default: return standard(request, async: false)
            }
        }
        await model.refreshImageCapabilities()
        precondition(model.supportsFeishuLocalFollowup(model.selected))
        let busy = await model.send(prompt, cid: cid)
        precondition(!busy && model.drafts[cid] == prompt && model.submissionErrors[cid] == "上一条续问正在处理")
        let accepted = await model.send(prompt, cid: cid)
        precondition(accepted && !model.isSending(cid) && model.drafts[cid] == "")
        precondition(model.messages.last?.execution?.label == "等待本机 Agent")
        precondition(posts.all.count == 2 && posts.all[1].timeoutInterval == 10)
        let submitted = body(posts.all[1])
        precondition(submitted["client_message_id"] as? String == body(posts.all[0])["client_message_id"] as? String)
        precondition(submitted["local_followup"] as? Bool == true && submitted["text"] as? String == prompt)
        precondition(submitted["parts"] == nil)
    }

    @MainActor func testTaskDetailCannotRegressNewerHistoryOrCrossConversation() async throws {
        let model = model(); let reads = Requests()
        let queued = try JSONDecoder().decode(EngineeringTask.self, from: data(job()))
        var detail = job(status: "running", canCancel: false)
        detail["progress"] = [["key": "codex", "kind": "status", "title": "执行中", "text": "公开步骤", "status": "running", "updated_at": 2]]
        var newest = row(1); var completed = job(status: "succeeded", delivery: "unknown", canCancel: false)
        completed["updated_at"] = 3
        newest["jobs"] = [completed]
        ReceptionProtocol.handler = { request in
            reads.append(request)
            if request.url!.path.hasSuffix("/tasks/job-one") { return (200, data(detail), 0.08) }
            return (200, data([newest]), 0)
        }
        let older = Task { await model.loadTaskDetails(queued) }
        try await waitFor { reads.all.count == 1 }
        model.selection = "one"; await model.loadMessages("one")
        await older.value
        precondition(model.tasksByConversation["one"]?["job-one"]?.status == "succeeded")
        precondition(model.tasksByConversation["one"]?["job-one"]?.delivery_status == "unknown")
        ReceptionProtocol.handler = { _ in (200, data(job(cid: "other", status: "succeeded")), 0) }
        await model.loadTaskDetails(queued)
        precondition(model.tasksByConversation["other"] == nil && model.taskDetailErrors["job-one"] != nil)
    }
    @MainActor func testRefreshRejectsPreviousConnectionScope() async throws {
        let model = model(); let reads = Requests()
        model.prepareConnectionScope("first")
        func conversation(_ cid: String) -> [String: Any] {
            ["id": cid, "platform": "desktop", "chat_id": cid, "title": cid, "is_direct": 1, "session_id": "session", "updated_at": 1]
        }
        ReceptionProtocol.handler = { request in
            reads.append(request)
            if request.url!.path == "/conversations" { return (200, data([conversation("old-scope")]), 0.08) }
            return standard(request)
        }
        let old = Task { await model.refresh() }
        try await waitFor { reads.all.contains { $0.url!.path == "/conversations" } }
        model.shutdown(); model.prepareConnectionScope("second"); model.connected = true
        ReceptionProtocol.handler = { request in
            if request.url!.path == "/conversations" { return (200, data([conversation("new-scope")]), 0) }
            if request.url!.path == "/activities" { return (200, data(["items": [["kind": "reception", "conversation_id": "new-scope", "turn_id": "new-turn", "job_id": "", "status": "accepted", "delivery_status": "not_created", "updated_at": 2]], "has_more": false]), 0) }
            return standard(request)
        }
        await model.refresh(); await old.value
        precondition(model.conversations.map(\.id) == ["new-scope"])
        precondition(model.workItems.map(\.conversation_id) == ["new-scope"])
    }

    @MainActor func testTurnPollingIsBoundedAndDoesNotBlockHistory() async throws {
        let model = model(); let reads = Requests()
        model.selection = "one"
        for index in 0..<9 {
            let turn = try JSONDecoder().decode(ReceptionTurn.self, from: data(receipt(cid: "chat-\(index)", turn: "turn-\(index)")))
            model.turnsByConversation[turn.conversation_id] = [turn.turn_id: turn]
        }
        ReceptionProtocol.handler = { request in
            reads.append(request)
            if request.url!.path.contains("/turns/") { return (404, data(["code": "not_found", "message": "synthetic unavailable"]), 0.15) }
            if request.url!.path == "/conversations/one/messages" { return (200, data([row(900)]), 0) }
            return standard(request)
        }
        await model.refresh()
        precondition(model.messages.map(\.id) == [900])
        precondition(model.submissionErrors.isEmpty, "History must complete while slow status reads are still pending")
        try await waitFor { model.submissionErrors.count == 4 }
        let turnReads = reads.all.filter { $0.url!.path.contains("/turns/") }
        precondition(turnReads.count == 4 && turnReads.allSatisfy { $0.timeoutInterval == 2 })
        await model.refreshTurns()
        precondition(reads.all.filter { $0.url!.path.contains("/turns/") }.count == 8)
        model.shutdown()
    }

    @MainActor func testSameScopeReconnectPreservesUnknownImageBody() async throws {
        let model = model(); let posts = Requests()
        model.prepareConnectionScope("same-database")
        model.drafts["one"] = "原图文需求"; model.imageDrafts["one"] = [image("B"), image("A")]
        ReceptionProtocol.handler = { request in
            if request.httpMethod == "POST" {
                posts.append(request)
                if posts.all.count == 1 { return (504, data(["message": "synthetic lost response"]), 0) }
                return (200, data(receipt(key: body(request)["client_message_id"] as! String, status: "answered")), 0)
            }
            return standard(request)
        }
        let first = await model.send("原图文需求", cid: "one")
        precondition(!first)
        model.shutdown(); model.prepareConnectionScope("same-database")
        precondition(model.imageDrafts["one"]?.map { $0.attachment!.attachment_id } == ["B", "A"])
        precondition(model.drafts["one"] == "原图文需求")
        model.connected = true; model.imageAttachmentsAvailable = true
        // Even stale/missing capability state cannot change an unknown POST's route.
        model.asyncTurnsAvailable = false
        let replayed = await model.send("原图文需求", cid: "one")
        precondition(replayed && posts.all.count == 2)
        precondition(posts.all.allSatisfy { $0.url!.path == "/conversations/one/turns" })
        precondition(body(posts.all[0])["client_message_id"] as? String == body(posts.all[1])["client_message_id"] as? String)
        let originalBody = try JSONSerialization.data(withJSONObject: body(posts.all[0]), options: .sortedKeys)
        let replayBody = try JSONSerialization.data(withJSONObject: body(posts.all[1]), options: .sortedKeys)
        precondition(originalBody == replayBody)
        model.drafts["one"] = "different scope must not inherit"; model.imageDrafts["one"] = [image("old-image")]
        model.shutdown(); model.prepareConnectionScope("different-database")
        precondition(model.drafts.isEmpty && model.imageDrafts.isEmpty && model.turnsByConversation.isEmpty)
    }

    @MainActor func testDetailCatchesUpOnceAfterHistoryAdvances() async throws {
        let model = model(); let reads = Requests()
        let queued = try JSONDecoder().decode(EngineeringTask.self, from: data(job()))
        var running = job(status: "running", canCancel: false)
        running["progress"] = [["key": "step", "kind": "status", "title": "旧步骤", "text": "", "status": "running", "updated_at": 2]]
        var final = job(status: "succeeded", delivery: "sent", canCancel: false)
        final["updated_at"] = 3
        final["progress"] = [["key": "step", "kind": "status", "title": "完成步骤", "text": "完成公开记录", "status": "completed", "updated_at": 3]]
        var history = row(1); var summary = final; summary["progress"] = []
        history["jobs"] = [summary]
        ReceptionProtocol.handler = { request in
            if request.url!.path.hasSuffix("/tasks/job-one") {
                reads.append(request)
                return reads.all.count == 1 ? (200, data(running), 0.08) : (200, data(final), 0)
            }
            return (200, data([history]), 0)
        }
        let detail = Task { await model.loadTaskDetails(queued) }
        try await waitFor { reads.all.count == 1 }
        model.selection = "one"; await model.loadMessages("one")
        await detail.value
        precondition(reads.all.count == 2)
        precondition(model.tasksByConversation["one"]?["job-one"]?.status == "succeeded")
        precondition(model.tasksByConversation["one"]?["job-one"]?.progress.first?.title == "完成步骤")
        precondition(model.taskDetailErrors["job-one"] == nil)
    }

}
