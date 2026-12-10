import Foundation

struct HistoryDelta: Decodable {
    let cursor: String
    let reset: Bool
    let messages: [ChatMessage]
}

struct HistoryCache {
    private var items: [String:ConversationHistory] = [:]
    private var order: [String] = []

    mutating func get(_ cid: String) -> ConversationHistory? {
        guard let value = items[cid] else { return nil }
        order.removeAll { $0 == cid }; order.append(cid)
        return value
    }
    mutating func put(_ cid: String, messages: [ChatMessage], hasOlder: Bool) -> String? {
        order.removeAll { $0 == cid }; order.append(cid)
        items[cid] = ConversationHistory(messages:Array(messages.suffix(500)), hasOlder:hasOlder || messages.count > 500)
        guard order.count > 8 else { return nil }
        let removed = order.removeFirst(); items[removed] = nil
        return removed
    }
}

private struct ConversationPage: Decodable {
    let items: [Conversation]
    let has_more: Bool
    let counts: [String:Int]
}

extension DesktopModel {
    func cacheHistory(_ cid: String) {
        if let evicted = historyCache.put(cid, messages:messages, hasOlder:hasOlder) {
            syncCursors[evicted] = nil
            let turns = turnsByConversation[evicted]?.filter { $0.value.active } ?? [:]
            let tasks = tasksByConversation[evicted]?.filter { $0.value.active } ?? [:]
            turnsByConversation[evicted] = turns.isEmpty ? nil : turns
            tasksByConversation[evicted] = tasks.isEmpty ? nil : tasks
        }
    }

    func updateListFilter(query: String, source: ConversationSource) {
        guard listQuery != query || listSource != source else { return }
        listQuery = query; listSource = source; listGeneration += 1
        guard pagedConversationListAvailable else { return }
        cachedSelection = selected; conversations = []; listCursor = nil; moreConversations = false
        loadingMoreConversations = false
        let generation = listGeneration
        Task {
            try? await Task.sleep(nanoseconds:150_000_000)
            guard generation == listGeneration && connected else { return }
            do { try await refreshConversationPage() }
            catch {
                if generation == listGeneration, !Task.isCancelled, !DesktopNotice.isCancelled(error) {
                    historyError = DesktopNotice.failure(.list, error).detail
                }
            }
        }
    }

    func loadMoreConversations() async {
        guard pagedConversationListAvailable && moreConversations && !loadingMoreConversations else { return }
        let generation = listGeneration
        loadingMoreConversations = true
        defer { if generation == listGeneration { loadingMoreConversations = false } }
        do { try await refreshConversationPage(more:true) }
        catch {
            if generation == listGeneration, !Task.isCancelled, !DesktopNotice.isCancelled(error) {
                historyError = DesktopNotice.failure(.list, error).detail
            }
        }
    }

    func refreshConversationPage(more: Bool = false) async throws {
        if loadingMoreConversations && !more { return }
        listRequestID += 1
        let requestID = listRequestID, generation = listGeneration, epoch = connectionGeneration
        var url = URLComponents()
        url.queryItems = [
            URLQueryItem(name: "q", value: String(listQuery.prefix(200))),
            URLQueryItem(name: "source", value: listSource.rawValue),
        ]
        if more, let cursor = listCursor {
            url.queryItems?.append(URLQueryItem(name:"before_time",value:String(cursor.updated_at)))
            url.queryItems?.append(URLQueryItem(name:"before_id",value:cursor.id))
        }
        func current() -> Bool {
            connected && !Task.isCancelled && requestID == listRequestID && generation == listGeneration && epoch == connectionGeneration
        }
        let page: ConversationPage
        do {
            page = try await request("/conversations/page?" + (url.percentEncodedQuery ?? "").replacingOccurrences(of:"+",with:"%2B"))
        } catch {
            guard current() else { throw CancellationError() }
            throw error
        }
        guard current() else { return }
        cachedSelection = selected
        // Merge refreshed rows by stable ID. A disjoint new front page starts a new paging window.
        let overlaps = !Set(page.items.map(\.id)).isDisjoint(with:conversations.map(\.id))
        let keepOlder = !more && conversations.count > page.items.count && overlaps && page.has_more
        var byID = Dictionary(uniqueKeysWithValues: (more || keepOlder ? conversations : []).map { ($0.id,$0) })
        page.items.forEach { byID[$0.id] = $0 }
        let sorted = byID.values.sorted { ($0.updated_at,$0.id) > ($1.updated_at,$1.id) }
        if conversations != sorted { conversations = sorted }
        if !keepOlder {
            if moreConversations != page.has_more { moreConversations = page.has_more }
            listCursor = page.items.last
        }
        if conversationCounts != page.counts { conversationCounts = page.counts }
        if !historyLoaded { historyLoaded = true }
        if historyError != nil { historyError = nil }
    }
}
