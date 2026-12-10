import SwiftUI

@main struct ThemeChecks {
    @MainActor static func main() async throws {
        let name = "HarnessThemeChecks-\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: name)!
        defer { defaults.removePersistentDomain(forName: name) }
        defaults.set("unsupported", forKey: "appearance.mode")
        defaults.set("still", forKey: "appearance.backdrop") // An existing installation may have this retired key.
        let initial = ThemeStore(defaults: defaults)
        precondition(initial.mode == .system && initial.accent == .neutral)
        initial.mode = .dark; initial.accent = .violet
        let restored = ThemeStore(defaults: defaults)
        precondition(restored.mode == .dark && restored.accent == .violet)
        precondition(NSApplication.shared.appearance?.name == .darkAqua)
        NSAppearance(named: .darkAqua)!.performAsCurrentDrawingAppearance {
            let black = NSColor(Palette.paper).usingColorSpace(.deviceRGB)!
            precondition(black.redComponent == 0 && black.greenComponent == 0 && black.blueComponent == 0,
                         "The dark workspace must be true black, not gray")
        }
        for accent in AccentStyle.allCases {
            let light = accent.fiberColors(dark: false), dark = accent.fiberColors(dark: true)
            precondition(light.base != dark.base && light.crest != dark.crest)
            precondition(light.base.count == 7 && dark.base.count == 7)
        }
        precondition(Set(AccentStyle.allCases.map { $0.fiberColors(dark: true).base }).count == 4)
        restored.mode = .system
        precondition(NSApplication.shared.appearance == nil)
        precondition(ThemeStore(defaults: defaults).mode == .system)
        try await checkAssistantProfile(defaults)
        print("Theme and assistant profile persistence, image import and fallback checks passed")
    }

    @MainActor private static func checkAssistantProfile(_ defaults: UserDefaults) async throws {
        let store = ThemeStore(defaults: defaults)
        precondition(store.assistantProfile.name(or: "CyberSAM") == "CyberSAM")
        precondition(store.assistantProfile.monogram == "SAM" && store.assistantAvatar == nil)
        store.assistantName = "  小舟 👩‍💻  "
        precondition(store.assistantProfile.name(or: "SAM") == "小舟 👩‍💻")

        // Only the green center of this landscape image should survive the square crop.
        let bitmap = CGContext(data: nil, width: 640, height: 160, bitsPerComponent: 8, bytesPerRow: 0,
                               space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
        bitmap.setFillColor(NSColor.red.cgColor)
        bitmap.fill(CGRect(x: 0, y: 0, width: 640, height: 160))
        bitmap.setFillColor(NSColor.green.cgColor)
        bitmap.fill(CGRect(x: 240, y: 0, width: 160, height: 160))
        let picture = NSBitmapImageRep(cgImage: bitmap.makeImage()!)
        let source = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".png")
        defer { try? FileManager.default.removeItem(at: source) }
        try picture.representation(using: .png, properties: [:])!.write(to: source)
        try await store.importAvatar(from: source)
        try FileManager.default.removeItem(at: source)

        let reopened = ThemeStore(defaults: defaults)
        precondition(reopened.assistantName == "小舟 👩‍💻")
        let preview = NSBitmapImageRep(data: reopened.assistantAvatar!.tiffRepresentation!)!
        precondition(preview.pixelsWide == preview.pixelsHigh && (160...AvatarThumbnail.size).contains(preview.pixelsWide))
        for x in [1, preview.pixelsWide / 2, preview.pixelsWide - 2] {
            let color = preview.colorAt(x: x, y: preview.pixelsHigh / 2)!.usingColorSpace(.deviceRGB)!
            precondition(color.greenComponent > 0.9 && color.redComponent < 0.1)
        }

        let previous = reopened.assistantAvatar
        try Data("invalid image".utf8).write(to: source)
        do {
            try await reopened.importAvatar(from: source)
            preconditionFailure("An invalid file must not replace the saved avatar")
        } catch {}
        precondition(reopened.assistantAvatar === previous && !reopened.importingAvatar)
        reopened.removeAvatar()
        let initialsOnly = ThemeStore(defaults: defaults)
        precondition(initialsOnly.assistantAvatar == nil && initialsOnly.assistantName == "小舟 👩‍💻")
        initialsOnly.assistantName = "   "
        let cleared = ThemeStore(defaults: defaults)
        precondition(cleared.assistantName.isEmpty && cleared.assistantProfile.monogram == "SAM")
    }
}
