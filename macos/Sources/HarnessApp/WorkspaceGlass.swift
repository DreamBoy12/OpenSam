import SwiftUI

struct WorkspaceGlass<Surface: InsettableShape>: View {
    let shape: Surface
    var highlighted = false
    var focused = false
    var blurred = false
    var visible = true
    @Environment(\.colorScheme) private var scheme
    @Environment(\.accessibilityReduceTransparency) private var reduceTransparency

    var body: some View {
        let dark = scheme == .dark
        if visible {
            ZStack {
                if reduceTransparency {
                    shape.fill(Palette.wash)
                } else {
                    // Headers and controls can sample the live backdrop. Repeated rows only need the tint and rim.
                    if blurred {
                        shape.fill(.ultraThinMaterial).opacity(highlighted ? 0.24 : 0.16)
                    }
                    shape.fill(.linearGradient(colors: dark
                        ? [.white.opacity(0.08), .black.opacity(0.12)]
                        : [.white.opacity(0.22), .white.opacity(0.04)],
                        startPoint: .top, endPoint: .bottom))
                    shape.inset(by: 1).strokeBorder(.linearGradient(
                        colors: [.white.opacity(dark ? 0.22 : 0.80), .white.opacity(dark ? 0.03 : 0.24)],
                        startPoint: .topLeading, endPoint: .bottomTrailing), lineWidth: 1)
                }
                if highlighted { shape.fill(Color.primary.opacity(0.07)) }
                shape.strokeBorder(Color.primary.opacity(focused ? 0.55 : reduceTransparency ? 0.32 : highlighted ? 0.25 : 0.16),
                                   lineWidth: 1)
            }
            .allowsHitTesting(false)
            .accessibilityHidden(true)
        }
    }
}

extension View {
    func workspaceGlass<S: InsettableShape>(
        in shape: S, highlighted: Bool = false, focused: Bool = false, blurred: Bool = false, visible: Bool = true
    ) -> some View {
        background { WorkspaceGlass(shape: shape, highlighted: highlighted, focused: focused, blurred: blurred, visible: visible) }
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
                        highlighted: focused, focused: focused, blurred: icon != nil)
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
                            shape.inset(by: 0.5).strokeBorder(
                                Color.white.opacity(scheme == .dark ? 0.20 : 0.25), lineWidth: 0.75)
                        }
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

struct GlassSegments<Option: Hashable>: View {
    let label: String
    let options: [Option]
    @Binding var selection: Option
    let title: (Option) -> String

    var body: some View {
        HStack(spacing: 3) {
            ForEach(options, id: \.self) { option in
                Button { selection = option } label: {
                    Text(title(option)).font(.callout).frame(maxWidth: .infinity)
                        .padding(.horizontal, 8).padding(.vertical, 4)
                        .workspaceGlass(in: RoundedRectangle(cornerRadius: 6), highlighted: true, visible: selection == option)
                        .contentShape(Rectangle())
                }.buttonStyle(.plain)
            }
        }
        .padding(3)
        .workspaceGlass(in: RoundedRectangle(cornerRadius: 9))
        .accessibilityRepresentation {
            Picker(label, selection: $selection) {
                ForEach(options, id: \.self) { option in Text(title(option)).tag(option) }
            }.pickerStyle(.segmented)
        }
        .onMoveCommand { direction in
            guard (direction == .left || direction == .right),
                  let index = options.firstIndex(of: selection) else { return }
            let next = index + (direction == .left ? -1 : 1)
            if options.indices.contains(next) { selection = options[next] }
        }
    }
}
