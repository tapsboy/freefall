import AppKit
import Darwin
import Foundation
import FreefallCoreLib

@MainActor
private final class FreefallAppDelegate: NSObject, NSApplicationDelegate {
    private let socketPath: String
    private let enableEventTap: Bool
    private var controller: CoreController?
    private var signalSources: [DispatchSourceSignal] = []
    private var isShuttingDown = false

    init(socketPath: String, enableEventTap: Bool) {
        self.socketPath = socketPath
        self.enableEventTap = enableEventTap
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let controller = CoreController(socketPath: socketPath) { [weak self] in
            Task { @MainActor in
                self?.beginGracefulShutdown()
            }
        }
        self.controller = controller

        do {
            try controller.start(enableEventTap: enableEventTap)
            fputs("[freefall-core] v\(CoreController.version) listening on \(socketPath)\n", stderr)
            fflush(stderr)
        } catch {
            fputs("[freefall-core] Fatal startup error: \(error)\n", stderr)
            fflush(stderr)
            NSApplication.shared.terminate(nil)
            return
        }

        installSignalHandlers()
    }

    func applicationWillTerminate(_ notification: Notification) {
        controller?.stopImmediate()
    }

    private func beginGracefulShutdown() {
        guard !isShuttingDown else { return }
        isShuttingDown = true
        Task { @MainActor [weak self] in
            if let controller = self?.controller {
                await controller.stop()
            }
            NSApplication.shared.terminate(nil)
        }
    }

    private func installSignalHandlers() {
        for sig in [SIGINT, SIGTERM] {
            signal(sig, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: sig, queue: .main)
            source.setEventHandler { [weak self] in
                fputs("[freefall-core] Received signal \(sig), shutting down...\n", stderr)
                fflush(stderr)
                self?.beginGracefulShutdown()
            }
            source.resume()
            signalSources.append(source)
        }
    }
}

private func defaultSocketPath() -> String {
    if let envPath = ProcessInfo.processInfo.environment["FREEFALL_SOCKET"], !envPath.isEmpty {
        return envPath
    }
    let home = FileManager.default.homeDirectoryForCurrentUser.path
    return "\(home)/Library/Caches/freefall/core.sock"
}

private func printUsage() {
    let usage = """
    freefall-core v\(CoreController.version) — Native macOS sidecar for freefall

    USAGE:
      freefall-core [--socket <path>] [--no-event-tap] [--version] [--help]

    OPTIONS:
      --socket <path>   Unix Domain Socket path (default: $FREEFALL_SOCKET or ~/Library/Caches/freefall/core.sock)
      --no-event-tap    Disable the CGEventTap takeover monitor (useful for automated tests)
      --version         Print version and exit
      --help            Show this help message
    """
    fputs(usage + "\n", stderr)
}

var socketPath = defaultSocketPath()
var enableEventTap = true

let cliArgs = Array(CommandLine.arguments.dropFirst())
var idx = 0
while idx < cliArgs.count {
    let arg = cliArgs[idx]
    switch arg {
    case "--socket":
        guard idx + 1 < cliArgs.count else {
            fputs("Error: --socket requires a path argument.\n", stderr)
            exit(2)
        }
        socketPath = cliArgs[idx + 1]
        idx += 2
    case "--no-event-tap":
        enableEventTap = false
        idx += 1
    case "--version":
        print(CoreController.version)
        exit(0)
    case "--help", "-h":
        printUsage()
        exit(0)
    default:
        fputs("Unknown argument: \(arg)\n", stderr)
        printUsage()
        exit(2)
    }
}

let app = NSApplication.shared
// Run as an accessory app: no Dock icon, never steals focus, full AppKit overlay support.
app.setActivationPolicy(.accessory)
private let delegate = FreefallAppDelegate(socketPath: socketPath, enableEventTap: enableEventTap)
app.delegate = delegate
app.run()
