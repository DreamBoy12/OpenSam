import SwiftUI

@MainActor final class WorkspacePanels: ObservableObject {
    struct Panel {
        let content: AnyView
        let dismissOnOutsideTap: Bool
    }

    @Published private(set) var active: Panel?
    var isPresented: Bool { active != nil }

    func present<Content: View>(dismissOnOutsideTap: Bool = false, _ makePanel: (@escaping () -> Void) -> Content) {
        guard active == nil else { return }
        let content = makePanel { [weak self] in self?.dismiss() }
        active = Panel(content: AnyView(content), dismissOnOutsideTap: dismissOnOutsideTap)
    }

    func dismiss() { active = nil }
}

struct WorkspacePanelHost<Content: View>: View {
    @ObservedObject var panels: WorkspacePanels
    @Environment(\.colorScheme) private var scheme
    @Environment(\.accessibilityReduceTransparency) private var reduceTransparency
    let content: Content

    init(panels: WorkspacePanels, @ViewBuilder content: () -> Content) {
        self.panels = panels
        self.content = content()
    }

    var body: some View {
        ZStack {
            content
                .blur(radius: panels.isPresented && !reduceTransparency ? 3 : 0)
                .opacity(panels.isPresented ? 0.34 : 1)
                .allowsHitTesting(!panels.isPresented)
                .disabled(panels.isPresented)
                .accessibilityHidden(panels.isPresented)
            if let panel = panels.active {
                Color.black.opacity(scheme == .dark ? 0.42 : 0.24).ignoresSafeArea()
                    .onTapGesture { if panel.dismissOnOutsideTap { panels.dismiss() } }
                    .accessibilityHidden(true)
                let shape = RoundedRectangle(cornerRadius: 16)
                panel.content
                    .background {
                        if reduceTransparency {
                            shape.fill(Palette.paper)
                        } else {
                            ZStack {
                                shape.fill(.regularMaterial)
                                shape.fill(Palette.paper.opacity(scheme == .dark ? 0.62 : 0.72))
                            }
                        }
                    }
                    .workspaceGlass(in: shape)
                    .clipShape(shape)
                    .shadow(color: .black.opacity(scheme == .dark ? 0.42 : 0.16), radius: 18, y: 8)
                    .padding(20)
                    .onExitCommand { panels.dismiss() }
                    .accessibilityElement(children: .contain)
                    .accessibilityAddTraits(.isModal)
            }
        }
        .environmentObject(panels)
        .buttonStyle(GlassButtonStyle())
    }
}
