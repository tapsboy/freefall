// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "freefall-core",
    platforms: [
        .macOS(.v14)
    ],
    products: [
        .executable(name: "freefall-core", targets: ["freefall-core"]),
        .library(name: "FreefallCoreLib", targets: ["FreefallCoreLib"]),
    ],
    targets: [
        .target(
            name: "FreefallCoreLib",
            path: "Sources/FreefallCoreLib",
            linkerSettings: [
                .linkedFramework("AppKit"),
                .linkedFramework("ApplicationServices"),
                .linkedFramework("CoreGraphics"),
                .linkedFramework("CoreImage"),
                .linkedFramework("CoreMedia"),
                .linkedFramework("CoreVideo"),
                .linkedFramework("ImageIO"),
                .linkedFramework("ScreenCaptureKit"),
                .linkedFramework("UniformTypeIdentifiers"),
            ]
        ),
        .executableTarget(
            name: "freefall-core",
            dependencies: ["FreefallCoreLib"],
            path: "Sources/freefall-core",
            linkerSettings: [.unsafeFlags(["-Xlinker", "-sectcreate", "-Xlinker", "__TEXT", "-Xlinker", "__info_plist", "-Xlinker", "VoiceInfo.plist"])]
        ),
        .testTarget(
            name: "FreefallCoreTests",
            dependencies: ["FreefallCoreLib"],
            path: "Tests/FreefallCoreTests"
        ),
    ]
)
