import AppKit
import SwiftUI

struct ProjectWorkspace: Codable {
    let path: String
    let revision: Int
}

extension DesktopModel {
    func loadProjectWorkspace() async {
        let generation = connectionGeneration
        do {
            let value: ProjectWorkspace = try await request("/project-workspace")
            guard generation == connectionGeneration, value.revision >= (projectWorkspace?.revision ?? 0) else { return }
            projectWorkspace = value
            projectWorkspaceError = nil
        } catch {
            if generation == connectionGeneration { projectWorkspaceError = error.localizedDescription }
        }
    }

    func selectProjectWorkspace(clear: Bool = false) async {
        guard connected, !changingProjectWorkspace else { return }
        let generation = connectionGeneration
        changingProjectWorkspace = true
        defer { if generation == connectionGeneration { changingProjectWorkspace = false } }
        if projectWorkspace == nil { await loadProjectWorkspace() }
        guard let current = projectWorkspace, generation == connectionGeneration else { return }
        var path = ""
        if !clear {
            let panel = NSOpenPanel()
            panel.title = "选择 Agent 使用的项目工作区"
            panel.prompt = "使用这个文件夹"
            panel.canChooseFiles = false
            panel.canChooseDirectories = true
            panel.allowsMultipleSelection = false
            if !current.path.isEmpty { panel.directoryURL = URL(fileURLWithPath: current.path) }
            guard panel.runModal() == .OK, let folder = panel.url else { return }
            path = folder.path
        }
        guard generation == connectionGeneration else { return }
        do {
            let data = try JSONEncoder().encode(ProjectWorkspace(path: path, revision: current.revision))
            let value: ProjectWorkspace = try await request("/project-workspace", method: "PUT", body: data)
            guard generation == connectionGeneration else { return }
            projectWorkspace = value
            projectWorkspaceError = nil
        } catch {
            guard generation == connectionGeneration else { return }
            let reason = error.localizedDescription
            await loadProjectWorkspace()
            if generation == connectionGeneration { projectWorkspaceError = reason }
        }
    }
}

struct ProjectWorkspaceView: View {
    @EnvironmentObject var model: DesktopModel

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("项目工作区").font(.system(size: 28, weight: .medium))
            Text("Codex、DeepSeek Harness 和 TRAE 从这里处理下一条项目任务。").foregroundStyle(.secondary)
            let path = model.projectWorkspace?.path ?? ""
            Label(path.isEmpty ? "沿用各执行端的目录" : path, systemImage: "folder")
                .textSelection(.enabled).accessibilityLabel("当前工作区")
            HStack {
                Button("选择文件夹…") { Task { await model.selectProjectWorkspace() } }
                    .buttonStyle(GlassButtonStyle(prominent: true))
                if !path.isEmpty {
                    Button("清除选择") { Task { await model.selectProjectWorkspace(clear: true) } }
                }
            }.disabled(!model.connected || model.changingProjectWorkspace)
            if let error = model.projectWorkspaceError {
                Text(error).font(.callout).foregroundStyle(.orange)
            }
        }.task { if model.connected { await model.loadProjectWorkspace() } }
    }
}
