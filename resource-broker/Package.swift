// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "ResourceBroker",
    platforms: [.macOS(.v13)],
    products: [
        .executable(name: "resource-broker", targets: ["resource-broker"]),
        .library(name: "ResourceBroker", targets: ["ResourceBroker"]),
    ],
    targets: [
        .target(name: "CDarwinShim"),
        .target(name: "ResourceBroker", dependencies: ["CDarwinShim"]),
        .executableTarget(name: "resource-broker", dependencies: ["ResourceBroker"]),
        .testTarget(name: "ResourceBrokerTests", dependencies: ["ResourceBroker"]),
    ],
    swiftLanguageModes: [.v5]
)
