// swift-tools-version: 5.9
import PackageDescription
let package = Package(name: "HarnessApp", platforms: [.macOS(.v13)], products: [.executable(name: "HarnessApp", targets: ["HarnessApp"])], targets: [.executableTarget(name: "HarnessApp", resources: [.copy("Resources/PlatformIcons")])])
