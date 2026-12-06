import SwiftUI

enum AppNavigationDestination: Equatable {
    case recovery, vault

    init?(url: URL) {
        guard ["rclonesync", "sicherpfad"].contains(url.scheme?.lowercased() ?? "") else { return nil }
        switch url.host?.lowercased() {
        case "recovery": self = .recovery
        case "vault": self = .vault
        default: return nil
        }
    }

    var notificationName: Notification.Name {
        switch self {
        case .recovery: .pushRecoveryNavigationRequested
        case .vault: .deviceVaultNavigationRequested
        }
    }
}

struct PendingAppNavigation: Equatable {
    private(set) var destination: AppNavigationDestination?
    private(set) var serverID: String?

    mutating func request(_ destination: AppNavigationDestination, serverID: String? = nil) {
        self.destination = destination
        self.serverID = serverID
    }

    mutating func consume(isSignedIn: Bool, currentServerID: String? = nil) -> Notification.Name? {
        guard isSignedIn, let destination else { return nil }
        self.destination = nil
        defer { self.serverID = nil }
        if let serverID, serverID != currentServerID { return nil }
        return destination.notificationName
    }
}

@main
struct RcloneMobileApp: App {
    @UIApplicationDelegateAdaptor(PushNotificationCoordinator.self) private var pushDelegate
    @StateObject private var model = AppModel()
    @StateObject private var albumBackup = AlbumBackupModel()

    init() {
        SicherpfadGlassAppearance.configure()
    }

    init() {
        SicherpfadGlassAppearance.configure()
    }

    var body: some Scene {
        WindowGroup {
            AppRootView(pushCoordinator: pushDelegate)
                .environmentObject(model)
                .environmentObject(albumBackup)
                .tint(.green)
                .task {
                    await model.restoreSession()
                    await VaultFilesLocation.retryPendingRemovals()
                }
        }
    }
}
private struct AppRootView: View {
    @EnvironmentObject private var model: AppModel
    @EnvironmentObject private var albumBackup: AlbumBackupModel
    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @AppStorage("pushPrimerDecision") private var pushPrimerDecision = "notAsked"
    @State private var showPushPrimer = false
    @State private var pendingNavigation = PendingAppNavigation()
    let pushCoordinator: PushNotificationCoordinator

    private var foregroundAlbum: AlbumBackupPlan? {
        guard scenePhase == .active else { return nil }
        return albumBackup.activePlan(for: model)
    }

    var body: some View {
        Group {
            switch model.phase {
            case .checking:
                LaunchStatusView()
            case .signedOut:
                LoginView()
            case .signedIn:
                Group {
                    if StorePreviewMode.opensDeviceVault {
                        NavigationStack { DeviceVaultView() }
                    } else {
                        RootTabView()
                    }
                }
                .task(id: pendingNavigation) {
                    // Wait until the signed-in navigation observers are mounted.
                    await Task.yield()
                    guard !Task.isCancelled else { return }
                    if let name = pendingNavigation.consume(
                        isSignedIn: model.phase == .signedIn,
                        currentServerID: model.currentPushServerID
                    ) {
                        NotificationCenter.default.post(name: name, object: nil)
                    }
                }
            }
        }
        .animation(reduceMotion ? nil : .smooth(duration: 0.32), value: model.phase)
        .task(id: foregroundAlbum) {
            if let plan = foregroundAlbum { await albumBackup.run(plan, model: model) }
        }
        .task(id: model.phase) {
            guard model.phase == .signedIn else {
                if model.phase == .signedOut {
                    pushCoordinator.unregisterLocally()
                }
                return
            }
            guard !model.isDemoMode else { return }
            if await pushCoordinator.registerIfAlreadyAuthorized() {
                await registerCurrentPushToken()
            } else if pushPrimerDecision == "notAsked" {
                showPushPrimer = true
            }
            consumePushNavigation()
        }
        .onReceive(NotificationCenter.default.publisher(for: .pushDeviceTokenReady)) { notification in
            guard let token = notification.userInfo?["token"] as? String,
                  let environment = notification.userInfo?["environment"] as? String else { return }
            Task {
                await model.registerPushDevice(token: token, environment: environment)
                consumePushNavigation()
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: .pushNavigationRequested)) { notification in
            guard let jobID = notification.userInfo?["job_id"] as? Int,
                  let serverID = notification.userInfo?["server_id"] as? String,
                  model.canHandlePush(serverID: serverID) else { return }
            model.requestRunNavigation(id: jobID)
            _ = pushCoordinator.consumePendingNavigationJobID(forServerID: serverID)
        }
        .onReceive(NotificationCenter.default.publisher(for: .pushRecoveryNavigationReceived)) { notification in
            guard let serverID = notification.userInfo?["server_id"] as? String,
                  model.canHandlePush(serverID: serverID) else { return }
            pendingNavigation.request(.recovery, serverID: serverID)
            _ = pushCoordinator.consumePendingRecoveryNavigation(forServerID: serverID)
        }
        .onReceive(NotificationCenter.default.publisher(for: .pushAuthorizationRequested)) { _ in
            guard model.phase == .signedIn else { return }
            showPushPrimer = true
        }
        .onReceive(NotificationCenter.default.publisher(for: .pushPauseRequested)) { notification in
            model.pauseSchedulerFromPush(serverID: notification.userInfo?["server_id"] as? String)
        }
        .onOpenURL { url in
            if let destination = AppNavigationDestination(url: url) {
                pendingNavigation.request(destination)
            }
        }
        .alert("Bei Sicherungsfehlern informieren?", isPresented: $showPushPrimer) {
            Button("Später", role: .cancel) {
                pushPrimerDecision = "later"
            }
            Button("Mitteilungen erlauben") {
                pushPrimerDecision = "accepted"
                Task {
                    let granted = await pushCoordinator.requestAuthorizationAndRegister()
                    if granted {
                        await registerCurrentPushToken()
                    } else {
                        model.actionMessage = "Mitteilungen sind nicht erlaubt. Du kannst sie später in iOS unter Einstellungen → Sicherpfad → Mitteilungen aktivieren."
                    }
                }
            }
        } message: {
            Text("Sicherpfad meldet nur Sicherungs- und Prüfprobleme. Erfolgreiche Läufe erzeugen keine Mitteilung. Die App funktioniert auch ohne Push vollständig.")
        }
    }

    private func registerCurrentPushToken() async {
        guard let registration = pushCoordinator.registration else { return }
        await model.registerPushDevice(
            token: registration.token,
            environment: registration.environment
        )
        consumePushNavigation()
    }

    private func consumePushNavigation() {
        guard let serverID = model.currentPushServerID else { return }
        if let jobID = pushCoordinator.consumePendingNavigationJobID(forServerID: serverID) {
            model.requestRunNavigation(id: jobID)
        }
        if pushCoordinator.consumePendingRecoveryNavigation(forServerID: serverID) {
            pendingNavigation.request(.recovery, serverID: serverID)
        }
    }
}

private struct LaunchStatusView: View {
    @EnvironmentObject private var model: AppModel
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var showRecoveryActions = false

    var body: some View {
        ZStack {
            SicherpfadGlassBackdrop()
            VStack(spacing: 16) {
                Image("SicherpfadMark")
                    .resizable().scaledToFit().frame(width: 68, height: 68)
                    .clipShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
                    .overlay {
                        RoundedRectangle(cornerRadius: 16, style: .continuous)
                            .strokeBorder(Color.white.opacity(0.45), lineWidth: 1)
                    }
                    .shadow(color: SicherpfadGlassPalette.emerald.opacity(0.42), radius: 16, y: 6)
                    .accessibilityHidden(true)
                ProgressView()
                    .tint(SicherpfadGlassPalette.emerald)
                Text("Verbindung wird geprüft …")
                    .font(.headline)
                if !model.serverAddress.isEmpty {
                    Text(model.serverAddress)
                        .font(.subheadline.monospaced())
                        .foregroundStyle(.secondary)
                        .multilineTextAlignment(.center)
                        .lineLimit(2)
                        .accessibilityLabel("Gespeicherter Server: \(model.serverAddress)")
                }
                if showRecoveryActions {
                    Text("Du kannst weiter warten oder die Verbindungseinstellungen prüfen.")
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                        .multilineTextAlignment(.center)
                    HStack(spacing: 12) {
                        Button("Abbrechen", role: .cancel) {
                            model.cancelSessionRestore()
                        }
                        .padding(.horizontal, 16)
                        .frame(minHeight: 44)
                        .buttonStyle(SicherpfadGlassSecondaryButtonStyle(cornerRadius: 12))
                        .accessibilityIdentifier("cancelSessionRestoreButton")
                        Button("Server ändern") {
                            model.changeServerDuringRestore()
                        }
                        .padding(.horizontal, 16)
                        .frame(minHeight: 44)
                        .buttonStyle(SicherpfadGlassProminentButtonStyle(cornerRadius: 12))
                        .accessibilityIdentifier("changeServerButton")
                    }
                }
            }
            .frame(maxWidth: 420)
            .padding(28)
            .sicherpfadGlassCard(cornerRadius: 28, accent: SicherpfadGlassPalette.emerald, prominent: true)
            .padding(.horizontal, 24)
        }
        .task {
            if reduceMotion {
                showRecoveryActions = true
                return
            }
            try? await Task.sleep(for: .seconds(2))
            guard !Task.isCancelled else { return }
            withAnimation { showRecoveryActions = true }
        }
    }
}
