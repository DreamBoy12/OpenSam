import SwiftUI
import ImageIO
import UniformTypeIdentifiers

struct AssistantProfile {
    var customName = ""
    var avatar: NSImage?

    func name(or fallback: String) -> String { customName.isEmpty ? fallback : customName }

    var monogram: String { customName.isEmpty ? "SAM" : String(customName.prefix(3)).uppercased() }
}

private struct AssistantProfileKey: EnvironmentKey {
    static let defaultValue = AssistantProfile()
}

extension EnvironmentValues {
    var assistantProfile: AssistantProfile {
        get { self[AssistantProfileKey.self] }
        set { self[AssistantProfileKey.self] = newValue }
    }
}

enum AvatarThumbnail {
    static let types: [UTType] = [.png, .jpeg, .heic, .webP]
    static let size = 256

    /// Keep an oriented, square thumbnail. The selected file can move after import.
    static func read(_ url: URL) throws -> Data {
        let scoped = url.startAccessingSecurityScopedResource()
        defer { if scoped { url.stopAccessingSecurityScopedResource() } }
        guard let source = CGImageSourceCreateWithURL(url as CFURL, nil),
              let type = CGImageSourceGetType(source) as String?, types.contains(where: { $0.identifier == type }),
              let metadata = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any],
              let width = metadata[kCGImagePropertyPixelWidth] as? Int,
              let height = metadata[kCGImagePropertyPixelHeight] as? Int, min(width, height) > 0 else {
            throw CocoaError(.fileReadCorruptFile)
        }
        // Size the short edge for the square crop, limiting the decode for very wide panoramas.
        let ratio = Double(max(width, height)) / Double(min(width, height))
        let longestEdge = Int(min(Double(size * 8), ceil(Double(size) * ratio)))
        let options: [CFString: Any] = [
            kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceThumbnailMaxPixelSize: longestEdge,
            kCGImageSourceShouldCacheImmediately: true
        ]
        guard let thumbnail = CGImageSourceCreateThumbnailAtIndex(source, 0, options as CFDictionary) else {
            throw CocoaError(.fileReadCorruptFile)
        }
        let side = min(size, thumbnail.width, thumbnail.height)
        let crop = CGRect(x: (thumbnail.width - side) / 2, y: (thumbnail.height - side) / 2, width: side, height: side)
        let png = NSMutableData()
        guard let square = thumbnail.cropping(to: crop),
              let destination = CGImageDestinationCreateWithData(png, UTType.png.identifier as CFString, 1, nil) else {
            throw CocoaError(.fileReadCorruptFile)
        }
        CGImageDestinationAddImage(destination, square, nil)
        guard CGImageDestinationFinalize(destination) else { throw CocoaError(.fileReadCorruptFile) }
        return png as Data
    }
}

struct AssistantPortrait: View {
    let profile: AssistantProfile
    let diameter: CGFloat

    var body: some View {
        ZStack {
            Circle().fill(Color.accentColor.opacity(0.12))
            if let avatar = profile.avatar {
                Image(nsImage: avatar).resizable().scaledToFill()
            } else {
                Text(verbatim: profile.monogram)
                    .font(.system(size: diameter * 0.24, weight: .semibold, design: .rounded))
                    .foregroundStyle(Color.accentColor)
                    .lineLimit(1).minimumScaleFactor(0.65).padding(3)
            }
        }
        .frame(width: diameter, height: diameter).clipShape(Circle())
        .overlay(Circle().strokeBorder(profile.avatar == nil ? Color.accentColor.opacity(0.35) : Palette.line))
        .accessibilityHidden(true)
    }
}

struct AssistantProfileSettings: View {
    @EnvironmentObject private var theme: ThemeStore
    @State private var choosingImage = false
    @State private var imageError: String?

    var body: some View {
        HStack(alignment: .center, spacing: 18) {
            Button { choosingImage = true } label: {
                AssistantPortrait(profile: theme.assistantProfile, diameter: 64)
            }.buttonStyle(.plain).disabled(theme.importingAvatar)
                .help("选择头像图片").accessibilityLabel("选择头像图片")
            VStack(alignment: .leading, spacing: 8) {
                Text("助手名称").font(.system(size: 13, weight: .semibold))
                TextField("CyberSAM", text: $theme.assistantName)
                    .textFieldStyle(.roundedBorder).frame(maxWidth: 280)
                    .accessibilityLabel("助手名称")
                HStack(spacing: 12) {
                    Button("更换头像…") { choosingImage = true }
                    if theme.assistantAvatar != nil {
                        Button("移除头像") { theme.removeAvatar(); imageError = nil }
                    }
                    if theme.importingAvatar { ProgressView().controlSize(.small) }
                }.controlSize(.small).disabled(theme.importingAvatar)
                if let imageError { Text(imageError).font(.caption).foregroundStyle(.red) }
            }
        }
        .fileImporter(isPresented: $choosingImage, allowedContentTypes: AvatarThumbnail.types) { result in
            Task { @MainActor in
                do {
                    let url = try result.get()
                    imageError = nil
                    try await theme.importAvatar(from: url)
                } catch let error as CocoaError where error.code == .userCancelled {
                    return
                } catch {
                    imageError = "无法读取这张图片，请选择 PNG、JPEG、HEIC 或 WebP 图片。"
                }
            }
        }
    }
}
