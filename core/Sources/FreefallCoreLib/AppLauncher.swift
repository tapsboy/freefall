import AppKit
import ApplicationServices
import Foundation

/// Structured outcome returned by the `app.open` RPC after launching and focusing an app.
public struct AppOpenResult: Sendable, Codable, Equatable {
    public let appName: String
    public let bundleId: String?
    public let pid: Int32?
    public let activated: Bool
    public let frontmostApp: String?

    public init(
        appName: String,
        bundleId: String?,
        pid: Int32?,
        activated: Bool,
        frontmostApp: String?
    ) {
        self.appName = appName
        self.bundleId = bundleId
        self.pid = pid
        self.activated = activated
        self.frontmostApp = frontmostApp
    }
}

/// Resolves, launches/reopens, unminimizes, and foreground-activates macOS applications.
public enum AppLauncher {
    private static var searchDirectories: [URL] {
        var dirs = [
            URL(fileURLWithPath: "/Applications", isDirectory: true),
            URL(fileURLWithPath: "/System/Applications", isDirectory: true),
            URL(fileURLWithPath: "/System/Applications/Utilities", isDirectory: true),
            URL(fileURLWithPath: NSHomeDirectory() + "/Applications", isDirectory: true),
            URL(fileURLWithPath: "/System/Library/CoreServices", isDirectory: true),
        ]
        if let appDir = FileManager.default.urls(for: .applicationDirectory, in: .localDomainMask).first,
           !dirs.contains(appDir) {
            dirs.insert(appDir, at: 0)
        }
        return dirs
    }

    /// Resolves a `.app` bundle URL by bundle identifier or case-insensitive application name.
    public static func resolveApplicationURL(named rawName: String) -> URL? {
        let trimmed = rawName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }

        if trimmed.contains("."),
           let byBundleId = NSWorkspace.shared.urlForApplication(withBundleIdentifier: trimmed) {
            return byBundleId
        }

        let targetLower = trimmed.lowercased()
        let targetWithSuffix = targetLower.hasSuffix(".app") ? targetLower : "\(targetLower).app"
        let fm = FileManager.default

        for dir in searchDirectories {
            guard let contents = try? fm.contentsOfDirectory(
                at: dir,
                includingPropertiesForKeys: nil,
                options: [.skipsHiddenFiles]
            ) else {
                continue
            }
            for item in contents {
                let nameLower = item.lastPathComponent.lowercased()
                if nameLower == targetWithSuffix || nameLower == targetLower {
                    return item
                }
            }
        }
        return nil
    }

    /// Launches or reopens `name`, unminimizes its main window if needed, and brings it to front.
    @MainActor
    public static func openAndActivate(name rawName: String, timeoutSeconds: Double = 2.0) async throws -> AppOpenResult {
        let trimmed = rawName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            throw RPCError(code: RPCErrorCode.invalidParams, message: "app.open requires a non-empty app name.")
        }

        let lower = trimmed.lowercased()
        let baseLower = lower.hasSuffix(".app") ? String(lower.dropLast(4)) : lower

        var targetApp = findRunningApplication(matching: baseLower, rawLower: lower)
        let resolvedURL = resolveApplicationURL(named: trimmed) ?? targetApp?.bundleURL

        if let url = resolvedURL {
            let config = NSWorkspace.OpenConfiguration()
            config.activates = true
            do {
                let opened = try await NSWorkspace.shared.openApplication(at: url, configuration: config)
                targetApp = opened
            } catch {
                // Fall back to `/usr/bin/open -a` if NSWorkspace failed directly.
                try await runOpenCommand(appName: trimmed)
            }
        } else if targetApp == nil {
            try await runOpenCommand(appName: trimmed)
        }

        if targetApp == nil {
            targetApp = findRunningApplication(matching: baseLower, rawLower: lower, bundleURL: resolvedURL)
        }

        if let app = targetApp {
            app.unhide()
            _ = app.activate()
            raiseWindowsViaAX(pid: app.processIdentifier)
        }

        let deadline = Date().addingTimeInterval(max(0.2, timeoutSeconds))
        while Date() < deadline {
            if targetApp == nil {
                targetApp = findRunningApplication(matching: baseLower, rawLower: lower, bundleURL: resolvedURL)
                if let app = targetApp {
                    app.unhide()
                    _ = app.activate()
                    raiseWindowsViaAX(pid: app.processIdentifier)
                }
            }

            let front = NSWorkspace.shared.frontmostApplication
            if let app = targetApp, front?.processIdentifier == app.processIdentifier {
                break
            }
            if let frontName = front?.localizedName?.lowercased(), frontName == baseLower {
                break
            }
            if let app = targetApp {
                _ = app.activate()
            }
            try? await Task.sleep(for: .milliseconds(100))
        }

        let front = NSWorkspace.shared.frontmostApplication
        let pid = targetApp?.processIdentifier
        let isActivated: Bool
        if let pid {
            isActivated = front?.processIdentifier == pid
        } else {
            isActivated = front?.localizedName?.lowercased() == baseLower
        }

        return AppOpenResult(
            appName: targetApp?.localizedName ?? trimmed,
            bundleId: targetApp?.bundleIdentifier,
            pid: pid,
            activated: isActivated,
            frontmostApp: front?.localizedName
        )
    }

    @MainActor
    private static func findRunningApplication(
        matching baseLower: String,
        rawLower: String,
        bundleURL: URL? = nil
    ) -> NSRunningApplication? {
        NSWorkspace.shared.runningApplications.first { app in
            if let name = app.localizedName?.lowercased(), name == baseLower || name == rawLower {
                return true
            }
            if let bid = app.bundleIdentifier?.lowercased(), bid == rawLower {
                return true
            }
            if let bundleURL, app.bundleURL?.standardizedFileURL == bundleURL.standardizedFileURL {
                return true
            }
            return false
        }
    }

    private static func raiseWindowsViaAX(pid: Int32) {
        let appAX = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(appAX, AccessibilityInspector.messagingTimeoutSeconds)
        AXUIElementSetAttributeValue(appAX, kAXFrontmostAttribute as CFString, kCFBooleanTrue)

        var windowsRef: CFTypeRef?
        let status = AXUIElementCopyAttributeValue(appAX, kAXWindowsAttribute as CFString, &windowsRef)
        guard status == .success, let windows = windowsRef as? [AXUIElement], let mainWin = windows.first else {
            return
        }

        var minimizedRef: CFTypeRef?
        if AXUIElementCopyAttributeValue(mainWin, kAXMinimizedAttribute as CFString, &minimizedRef) == .success,
           let minimized = minimizedRef as? Bool,
           minimized {
            AXUIElementSetAttributeValue(mainWin, kAXMinimizedAttribute as CFString, kCFBooleanFalse)
        }
        AXUIElementPerformAction(mainWin, kAXRaiseAction as CFString)
    }

    private static func runOpenCommand(appName: String) async throws {
        try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: "/usr/bin/open")
            proc.arguments = ["-a", appName]
            let errPipe = Pipe()
            proc.standardOutput = FileHandle.nullDevice
            proc.standardError = errPipe
            proc.terminationHandler = { process in
                if process.terminationStatus == 0 {
                    cont.resume()
                } else {
                    let data = errPipe.fileHandleForReading.readDataToEndOfFile()
                    let msg = String(data: data, encoding: .utf8)?
                        .trimmingCharacters(in: .whitespacesAndNewlines)
                    cont.resume(throwing: RPCError(
                        code: RPCErrorCode.inputFailed,
                        message: (msg?.isEmpty == false) ? msg! : "Failed to open \(appName)."
                    ))
                }
            }
            do {
                try proc.run()
            } catch {
                cont.resume(throwing: RPCError(
                    code: RPCErrorCode.inputFailed,
                    message: "Failed to launch /usr/bin/open for \(appName): \(error.localizedDescription)"
                ))
            }
        }
    }
}
