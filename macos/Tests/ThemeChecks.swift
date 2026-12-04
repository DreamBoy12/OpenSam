import SwiftUI

@main struct ThemeChecks {
    @MainActor static func main() {
        let name = "HarnessThemeChecks-\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: name)!
        defer { defaults.removePersistentDomain(forName: name) }
        defaults.set("unsupported", forKey: "appearance.mode")
        let initial = ThemeStore(defaults: defaults)
        precondition(initial.mode == .system && initial.accent == .neutral && initial.backdrop == .animated)
        initial.mode = .dark; initial.accent = .violet
        let restored = ThemeStore(defaults: defaults)
        precondition(restored.mode == .dark && restored.accent == .violet)
        precondition(NSApplication.shared.appearance?.name == .darkAqua)
        NSAppearance(named: .darkAqua)!.performAsCurrentDrawingAppearance {
            let black = NSColor(Palette.paper).usingColorSpace(.deviceRGB)!
            precondition(black.redComponent == 0 && black.greenComponent == 0 && black.blueComponent == 0,
                         "The dark workspace must be true black, not gray")
        }
        restored.backdrop = .still
        precondition(ThemeStore(defaults: defaults).backdrop == .still)
        restored.backdrop = .off
        precondition(ThemeStore(defaults: defaults).backdrop == .off)
        defaults.set("unsupported", forKey: "appearance.backdrop")
        precondition(ThemeStore(defaults: defaults).backdrop == .animated)
        for accent in AccentStyle.allCases {
            let light = accent.fiberColors(dark: false), dark = accent.fiberColors(dark: true)
            precondition(light.base != dark.base && light.crest != dark.crest)
            precondition(light.base.count == 7 && dark.base.count == 7)
        }
        precondition(Set(AccentStyle.allCases.map { $0.fiberColors(dark: true).base }).count == 4)
        restored.mode = .system
        precondition(NSApplication.shared.appearance == nil)
        precondition(ThemeStore(defaults: defaults).mode == .system)
        print("Theme persistence, fallback and system appearance checks passed")
    }
}
