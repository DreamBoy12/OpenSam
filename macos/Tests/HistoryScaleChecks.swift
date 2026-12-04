// Exercise the native cache and draft lifetime across session switches.
import Foundation
import Darwin

@main struct HistoryScaleChecks {
    @MainActor static func main() {
        let model = DesktopModel()
        model.connected = true
        for chat in 0..<32 {
            let cid = "fixture-\(chat)"
            model.selection = cid
            model.activateConversation(cid)
            model.drafts[cid] = "draft-\(chat)"
            model.messages = (0..<500).map { row in
                let text = String(repeating:"x",count:4096) + "-\(chat)-\(row)"
                return ChatMessage(id:row+1,role:"user",sender_id:"a",sender_name:"A",corp_id:"",
                    text:text,files:[],status:"generated",created_at:1,execution:nil)
            }
            model.loadedConversation = cid
            model.hasOlder = true
        }
        model.selection = "fixture-0"
        model.activateConversation(model.selection)
        #if BOUNDED_HISTORY
        precondition(model.messages.isEmpty)
        model.selection = "fixture-30"
        model.activateConversation(model.selection)
        precondition(model.messages.count == 500 && model.hasOlder)
        #else
        precondition(model.messages.count == 500)
        #endif
        precondition(model.drafts.count == 32 && model.drafts["fixture-0"] == "draft-0")
        var usage = rusage()
        precondition(getrusage(RUSAGE_SELF, &usage) == 0)
        print("32 conversations × 500 messages × 4 KiB, peak RSS \(usage.ru_maxrss) bytes, 32 drafts retained")
    }
}
