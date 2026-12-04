import SwiftUI
import AppKit

struct ConnectedAppIcons: View {
    let connected: Bool
    let reliable: Bool
    let bridge: BridgeStatus
    private var platforms: [String] {
        ["dingtalk", "feishu"].filter {
            IMConnectionIndicator.resolve(platform: $0, connected: connected, reliable: reliable, bridge: bridge).online
        }
    }
    private static let icons: [String: NSImage] = {
        let bundle: Bundle?
        if Bundle.main.bundleURL.pathExtension == "app" {
            bundle = Bundle.main.url(forResource: "HarnessApp_HarnessApp", withExtension: "bundle").flatMap(Bundle.init(url:))
        } else { bundle = Bundle.module }
        var result: [String: NSImage] = [:]
        for platform in ["dingtalk", "feishu"] {
            if let url = bundle?.url(forResource: platform, withExtension: "png", subdirectory: "PlatformIcons"),
               let image = NSImage(contentsOf: url) { result[platform] = image }
        }
        return result
    }()
    var body: some View {
        if !platforms.isEmpty {
            HStack(spacing: 4) {
                ForEach(platforms, id: \.self) { platform in
                    if let icon = Self.icons[platform] {
                        Image(nsImage: icon).resizable().interpolation(.high).frame(width: 22, height: 22)
                            .help("\(platform == "dingtalk" ? "钉钉" : "飞书")：已连接")
                            .accessibilityLabel("\(platform == "dingtalk" ? "钉钉" : "飞书")已连接")
                    }
                }
            }
        }
    }
}
