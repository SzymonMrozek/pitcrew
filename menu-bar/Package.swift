// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "PitcrewMenuBar",
    platforms: [.macOS(.v14)],
    products: [
        .executable(name: "pitcrew-menu-bar", targets: ["PitcrewMenuBar"]),
    ],
    targets: [
        .target(name: "PitcrewMenuBarCore"),
        .executableTarget(name: "PitcrewMenuBar", dependencies: ["PitcrewMenuBarCore"]),
        .testTarget(name: "PitcrewMenuBarCoreTests", dependencies: ["PitcrewMenuBarCore", "PitcrewMenuBar"]),
    ]
)
