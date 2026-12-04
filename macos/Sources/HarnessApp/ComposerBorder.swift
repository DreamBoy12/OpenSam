import SwiftUI
import AppKit

/// An isolated decorative layer: typing never recreates the editor or its focus.
struct ComposerBorder: View {
    let shape: RoundedRectangle
    let hasContent: Bool
    let hovered: Bool
    let focused: Bool
    var active = true
    @Environment(\.colorScheme) private var scheme
    @Environment(\.accessibilityReduceMotion) private var reducedMotion
    @Environment(\.scenePhase) private var phase
    @Environment(\.controlActiveState) private var controlState
    @State private var appActive = NSApp?.isActive ?? true
    @State private var origin = Date()
    @State private var elapsed = 0.0

    private var highlighted: Bool { hasContent || hovered }

    private var moving: Bool {
        highlighted && active && !reducedMotion && phase == .active && appActive && controlState != .inactive
    }
    var body: some View {
        ZStack {
            if focused { shape.strokeBorder(Color.primary.opacity(0.55), lineWidth: 1) }
            if highlighted {
                TimelineView(.animation(minimumInterval: 1 / 30, paused: !moving)) { frame in
                    let time = elapsed + (moving ? max(0, frame.date.timeIntervalSince(origin)) : 0)
                    spectrum(time: time)
                }
            }
        }
        .allowsHitTesting(false).accessibilityHidden(true)
        .onChange(of: moving) { now in
            if now { origin = Date() }
            else { elapsed += max(0, Date().timeIntervalSince(origin)) }
        }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in appActive = true }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didResignActiveNotification)) { _ in appActive = false }
    }

    private func spectrum(time: Double) -> some View {
        let colors: [Color] = scheme == .dark
            ? [Color(red: 0.30, green: 0.76, blue: 0.91), Color(red: 0.61, green: 0.26, blue: 1),
               Color(red: 0.94, green: 0.49, blue: 0.88), Color(red: 0.51, green: 0.65, blue: 1),
               Color(red: 0.30, green: 0.76, blue: 0.91)]
            : [Color(red: 0.08, green: 0.47, blue: 0.66), Color(red: 0.46, green: 0.20, blue: 0.82),
               Color(red: 0.73, green: 0.22, blue: 0.57), Color(red: 0.23, green: 0.40, blue: 0.82),
               Color(red: 0.08, green: 0.47, blue: 0.66)]
        let gradient = AngularGradient(colors: colors, center: .center,
            startAngle: .degrees(time * 30), endAngle: .degrees(time * 30 + 360))
        return ZStack {
            shape.strokeBorder(gradient, lineWidth: 3).blur(radius: 3).opacity(scheme == .dark ? 0.55 : 0.25)
            shape.strokeBorder(gradient, lineWidth: 1.7)
        }
    }
}
