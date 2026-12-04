// Synthetic SwiftUI render only; no application, control service or real history is started.
import SwiftUI
import AppKit

@main struct AgentWorkVisualChecks {
    @MainActor static func main() throws {
        _ = NSApplication.shared
        NSApp.setActivationPolicy(.accessory)
        let directory = URL(fileURLWithPath: CommandLine.arguments.dropFirst().first ?? "/tmp/sam-p6-state-previews")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let model = DesktopModel()
        let examples: [(String, String?, String)] = [("interpreting", nil, "not_created"),
            ("awaiting_user", nil, "not_created"), ("engineering_queued", "queued", "not_created"),
            ("engineering_queued", "running", "not_created"), ("engineering_queued", "succeeded", "failed"),
            ("engineering_queued", "succeeded", "unknown")]
        let rows = examples.enumerated().map { index, value in
            let jobID = "job_sample_\(index)"
            let turn = ReceptionTurn(conversation_id: "synthetic", turn_id: "turn_\(index)", client_message_id: "input_\(index)",
                message_key: "synthetic:input_\(index)", status: value.0, status_url: "", result_message_keys: [],
                job_ids: value.1 == nil ? [] : [jobID], context_update_id: "", error_code: "", updated_at: 1)
            let jobs = value.1.map { [EngineeringTask(conversation_id: "synthetic", job_id: jobID, status: $0,
                created_at: 1, updated_at: 2, progress: [], result_message_key: "", result: nil,
                delivery_status: value.2, deliveries: [], can_cancel: $0 == "queued", context_update_ids: [])] } ?? []
            return ChatMessage(id: index, role: "user", sender_id: "synthetic", sender_name: "合成示例", corp_id: "",
                text: "", files: [], status: "generated", created_at: 1, execution: nil, reception: turn, jobs: jobs)
        }
        for dark in [false, true] {
            NSApp.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
            let content = VStack(alignment: .leading, spacing: 16) {
                Text("接待、工程与送达状态").font(.system(size: 18, weight: .medium))
                ForEach(rows) { row in AgentWorkView(message: row, conversationID: "synthetic") }
            }.padding(28).frame(width: 740).background(Palette.paper)
                .environmentObject(model).environment(\.colorScheme, dark ? .dark : .light)
            let renderer = ImageRenderer(content: content)
            renderer.scale = 1
            guard let image = renderer.cgImage else { fatalError("State rendering failed") }
            precondition(image.width == 740 && image.height > 600)
            let bitmap = NSBitmapImageRep(cgImage: image)
            try bitmap.representation(using: .png, properties: [:])!.write(to: directory.appendingPathComponent(dark ? "states-dark.png" : "states-light.png"))
        }
        print("Synthetic state snapshots: \(directory.path)")
    }
}
