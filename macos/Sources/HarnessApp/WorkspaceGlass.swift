import SwiftUI

struct WorkspaceGlass<Surface: InsettableShape>: View {
    let shape: Surface
    var highlighted = false
    var focused = false
    var material: Material = .thin
    var bordered = true
    var visible = true
    @Environment(\.accessibilityReduceTransparency) private var reduceTransparency
    @Environment(\.colorSchemeContrast) private var contrast
    @Environment(\.displayScale) private var displayScale

    var body: some View {
        if visible {
            ZStack {
                if reduceTransparency {
                    shape.fill(Palette.wash)
                } else {
                    shape.fill(material)
                }
                if highlighted { shape.fill(Color.primary.opacity(0.08)) }
                if bordered {
                    let strongEdge = contrast == .increased || reduceTransparency
                    shape.strokeBorder(Color.primary.opacity(focused ? 0.65 : strongEdge ? 0.40 : 0.16),
                                       lineWidth: focused ? 1.5 : 1 / displayScale)
                }
            }
            .allowsHitTesting(false)
            .accessibilityHidden(true)
        }
    }
}

extension View {
    func workspaceGlass<S: InsettableShape>(
        in shape: S, highlighted: Bool = false, focused: Bool = false,
        material: Material = .thin, bordered: Bool = true, visible: Bool = true
    ) -> some View {
        background {
            WorkspaceGlass(shape: shape, highlighted: highlighted, focused: focused,
                           material: material, bordered: bordered, visible: visible)
        }
    }
}

struct GlassTextField: View {
    let prompt: String
    @Binding var text: String
    var icon: String? = nil
    var label: String? = nil
    @FocusState private var focused: Bool

    var body: some View {
        HStack(spacing: 8) {
            if let icon {
                Image(systemName: icon).foregroundStyle(.secondary).accessibilityHidden(true)
            }
            ZStack(alignment: .leading) {
                if text.isEmpty {
                    Text(prompt).foregroundStyle(Palette.controlHint).lineLimit(1)
                        .allowsHitTesting(false).accessibilityHidden(true)
                }
                TextField("", text: $text).textFieldStyle(.plain).focused($focused)
                    .accessibilityLabel(label ?? prompt)
            }
        }
        .padding(.horizontal, 10).padding(.vertical, icon == nil ? 6 : 10)
        .workspaceGlass(in: RoundedRectangle(cornerRadius: icon == nil ? 8 : 10),
                        highlighted: focused, focused: focused, material: icon == nil ? .thin : .regular)
    }
}

struct GlassButtonStyle: ButtonStyle {
    var prominent = false
    @Environment(\.isEnabled) private var isEnabled
    @Environment(\.isFocused) private var isFocused
    @Environment(\.workspaceAccent) private var accent
    @Environment(\.colorScheme) private var scheme

    func makeBody(configuration: Configuration) -> some View {
        let shape = RoundedRectangle(cornerRadius: 7)
        let emphasized = prominent && isEnabled
        let labelColor: Color = {
            if configuration.role == .destructive { return Color(nsColor: .systemRed) }
            if emphasized {
                if accent == .neutral { return scheme == .dark ? Color.black : Color.white }
                return Color.white
            }
            return Color.primary
        }()
        configuration.label
            .fontWeight(emphasized ? .medium : nil)
            .foregroundStyle(labelColor)
            .opacity(isEnabled ? (configuration.isPressed && emphasized ? 0.88 : 1) : 0.48)
            .padding(.horizontal, 12).padding(.vertical, 6)
            .background {
                if emphasized {
                    let fill: Color = accent == .neutral
                        ? (scheme == .dark ? Color.white.opacity(0.92) : Color(white: 0.14))
                        : accent.color
                    shape.fill(fill.opacity(configuration.isPressed ? 0.82 : 1))
                        .overlay {
                            if isFocused { shape.strokeBorder(Color.primary.opacity(0.6), lineWidth: 1.5) }
                        }
                } else {
                    WorkspaceGlass(shape: shape, highlighted: isEnabled && configuration.isPressed,
                                   focused: isFocused)
                }
            }
            .contentShape(shape)
    }
}

struct GlassMenuPicker: View {
    let label: String
    let options: [String]
    @Binding var selection: String
    let title: (String) -> String

    var body: some View {
        Menu(title(selection)) {
            ForEach(options, id: \.self) { option in
                Button { selection = option } label: {
                    if option == selection { Label(title(option), systemImage: "checkmark") }
                    else { Text(title(option)) }
                }
            }
        }
        .menuStyle(.borderlessButton)
        .fixedSize(horizontal: false, vertical: true)
        .padding(.horizontal, 8).padding(.vertical, 4)
        .workspaceGlass(in: RoundedRectangle(cornerRadius: 7))
        .accessibilityLabel(label)
        .accessibilityValue(title(selection))
    }
}
