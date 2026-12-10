import Foundation

@main struct ChatTurnChecks {
    static func message(_ id: Int, _ role: String, _ key: String?, reception: ReceptionTurn? = nil) -> ChatMessage {
        ChatMessage(id: id, role: role, sender_id: role == "user" ? "local-owner" : "assistant", sender_name: "", corp_id: "", text: "test", files: [], status: "generated", created_at: Double(id), execution: nil, message_key: key, reception: reception)
    }
    static func main() {
        let first = message(1, "user", "a"), second = message(2, "user", "b")
        var signed = message(3, "assistant", "a:reply")
        precondition(signed.signedText == signed.text)
        signed.reply_footer = "[本任务由 Sam 处理完成]"
        precondition(signed.signedText == "test\n\n[本任务由 Sam 处理完成]")
        let groups = ChatTurnDisplay.group([first, second, message(3, "assistant", "b:reply"), message(4, "assistant", "a:reply")])
        precondition(groups.count == 2 && groups[0].answers.map(\.id) == [4] && groups[1].answers.map(\.id) == [3], "Interleaved replies must follow identity, never nearest user")
        let unknown = ChatTurnDisplay.group([first, message(5, "assistant", nil)])
        precondition(unknown.count == 2 && unknown[0].answers.isEmpty, "Unidentified history must not be guessed")
        let turn = ReceptionTurn(conversation_id: "c", turn_id: "t", client_message_id: "request", message_key: "request", status: "answered", status_url: "", result_message_keys: ["turn:t:final"], job_ids: [], context_update_id: "", error_code: "", updated_at: 2)
        let question = message(10, "user", "request", reception: turn)
        let answer = message(11, "assistant", "turn:t:final", reception: turn)
        precondition(ChatTurnDisplay.group([question]).first?.id == ChatTurnDisplay.group([question, answer]).first?.id, "The thinking header must retain identity when an answer arrives")
        precondition(ChatTurnDisplay.group([question, answer]).count == 1)
        let partial = ChatTurnDisplay.group([answer])
        precondition(partial.count == 1 && partial[0].question == nil && partial[0].work?.reception?.turn_id == "t", "A page without the question must retain the answer and its process")
        var engineering = question
        engineering.jobs = [EngineeringTask(conversation_id: "c", job_id: "job", status: "succeeded", created_at: 1, updated_at: 3, progress: [], result_message_key: "job:result", result: nil, delivery_status: "unknown", deliveries: [], can_cancel: false, context_update_ids: [])]
        let engineeringResult = message(12, "assistant", "job:result")
        let combined = ChatTurnDisplay.group([engineering, answer, engineeringResult])
        precondition(combined.count == 1 && combined[0].answers.map(\.id) == [11,12], "Reception and engineering share exactly one assistant header")
        precondition(combined[0].work?.jobs?.first?.delivery_status == "unknown", "Grouping must preserve delivery uncertainty")
        precondition(ChatTurnDisplay.group([]).isEmpty)
        let worker = ChatMessage(id: 13, role: "assistant", sender_id: "agent:worker", sender_name: "独立执行者",
                                 corp_id: "", text: "", files: [], status: "generated", created_at: 1, execution: nil)
        let builtin = ChatMessage(id: 14, role: "assistant", sender_id: "agent:sam-loop1", sender_name: "SAM1",
                                  corp_id: "", text: "", files: [], status: "generated", created_at: 1, execution: nil)
        precondition(!first.usesAssistantProfile(builtinSenderID: nil) && signed.usesAssistantProfile(builtinSenderID: nil))
        precondition(builtin.usesAssistantProfile(builtinSenderID: "agent:sam-loop1"))
        precondition(!worker.usesAssistantProfile(builtinSenderID: "agent:sam-loop1") && worker.author == "独立执行者")
        print("Turn grouping and assistant identity checks passed")
    }
}
