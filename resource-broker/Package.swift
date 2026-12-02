// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "ResourceBroker",
    platforms: [.macOS(.v13)],
    products: [
        .executable(name: "resource-broker", targets: ["resource-broker"]),
    ],
    targets: [
        .target(name: "ResourceBrokerCore"),
        .executableTarget(name: "resource-broker", dependencies: ["ResourceBrokerCore"]),
        .testTarget(name: "ResourceBrokerTests", dependencies: ["ResourceBrokerCore"]),
    ],
    cLanguageStandard: .c17
)
