import SwiftUI
import AuthenticationServices

struct SystemView: View {
    @EnvironmentObject private var model: AppModel
    @Binding var showingSettings: Bool
    @State private var showPauseOptions = false
    @State private var confirmResume = false
    @State private var showRemoteSetup = false

    var body: some View {
        List {
            Section("Speicher verbinden") {
                Button { showRemoteSetup = true } label: {
                    Label("Cloud-Speicher anmelden", systemImage: "externaldrive.badge.plus")
                }
                NavigationLink { CryptRemoteWizardView() } label: {
                    Label("Verschlüsseltes Remote (Crypt) anlegen", systemImage: "lock.icloud")
                }
                if !model.isDemoMode {
                    NavigationLink { VaultFilesLocationView() } label: {
                        Label("Dateien-App", systemImage: "folder")
                    }
                }
            }
            if let system = model.overview?.system {
                Section("Server") {
                    LabeledContent("Hostname", value: system.hostname)
                    LabeledContent("Umgebung", value: system.virtualization)
                    LabeledContent("Adresse", value: system.addresses.first ?? "–")
                    LabeledContent("Laufzeit", value: AppFormat.elapsed(system.uptimeSeconds))
                }
                Section("Auslastung") {
                    UsageRow(title: "CPU", value: system.cpu.loadPercent, detail: "\(system.cpu.capacity.formatted()) Kerne", symbol: "cpu")
                    UsageRow(title: "Arbeitsspeicher", value: system.memory.percentUsed, detail: "\(AppFormat.bytes(system.memory.usedBytes)) von \(AppFormat.bytes(system.memory.totalBytes))", symbol: "memorychip")
                    UsageRow(title: "Datenträger", value: system.dataDisk.percentUsed, detail: "\(AppFormat.bytes(system.dataDisk.freeBytes)) frei", symbol: "internaldrive")
                }
                schedulerSection
                Section("Spezialwerkzeuge") {
                    NavigationLink { DeviceVaultView() } label: {
                        Label("Geräte-Vault", systemImage: "iphone.and.arrow.forward")
                    }
                    NavigationLink { RecoveryCenterView() } label: {
                        Label("Recovery Center", systemImage: "lifepreserver")
                    }
                    NavigationLink { PBSToolsView() } label: {
                        HStack {
                            Label("Proxmox Backup Server", systemImage: "shippingbox.and.arrow.backward")
                            Spacer()
                            StatusBadge(status: model.pbs?.running == true ? "running" : model.pbs?.enabled == true ? "ok" : nil)
                        }
                    }
                    NavigationLink { PushStatusView() } label: {
                        Label("Push-Mitteilungen", systemImage: "bell.badge")
                    }
                    NavigationLink { LockdownControlView() } label: {
                        Label("Notfall-Lockdown (Panik-Knopf)", systemImage: "hand.raised.fill")
                    }
                    NavigationLink { ObjectLockAndScrubView() } label: {
                        Label("Schutzsiegel, Canary & Bitrot-Scrub", systemImage: "lock.shield")
                    }
                    NavigationLink { CloudQuotaAndBudgetView() } label: {
                        Label("Cloud-Kontingent & Egress-Wächter", systemImage: "icloud.and.arrow.up")
                    }
                    NavigationLink { VersionsLifecycleView() } label: {
                        Label("Versionsverwaltung (GFS)", systemImage: "clock.arrow.2.circlepath")
                    }
                    NavigationLink { BandwidthHeatmapView() } label: {
                        Label("Bandbreiten-Heatmap & Zeitfenster", systemImage: "chart.bar.xaxis")
                    }
                    NavigationLink { WebAuthnSecurityView() } label: {
                        Label("Passkeys & Sicherheitsschlüssel", systemImage: "person.badge.key")
                    }
                    NavigationLink { DeviceSessionsView() } label: {
                        Label("Aktive Gerätesitzungen", systemImage: "laptopcomputer.and.iphone")
                    }
                }
                if let warnings = model.overview?.securityWarnings, !warnings.isEmpty {
                    Section("Web-Sicherheit") {
                        ForEach(warnings, id: \.self) { warning in
                            Label {
                                Text(warning).font(.subheadline)
                            } icon: {
                                Image(systemName: "exclamationmark.shield.fill")
                                    .foregroundStyle(.orange)
                            }
                        }
                    }
                }
                diagnosticsSection
                Section("Software") {
                    LabeledContent("Sicherpfad Server", value: model.overview?.app.version ?? "–")
                    LabeledContent("Python", value: system.python)
                    LabeledContent("Kernel", value: system.kernel)
                }
            } else {
                switch model.overviewState {
                case let .failed(message):
                    LoadFailureView(title: "Systemdaten nicht geladen", message: message) {
                        Task { await model.refresh() }
                    }
                default:
                    LoadingSection(label: "Systemdaten werden geladen …")
                }
            }
            Section("Informationen") {
                NavigationLink { LegalInformationView() } label: {
                    Label("Projektinformationen", systemImage: "info.circle")
                }
            }
        }
        .sicherpfadGlassScreen()
        .navigationTitle("System")
        .sheet(isPresented: $showRemoteSetup) { RemoteSetupView() }
        .toolbar {
            ToolbarItem(placement: .topBarLeading) { SettingsButton(showingSettings: $showingSettings) }
            ToolbarItem(placement: .topBarTrailing) {
                Button { Task { await model.refresh() } } label: { Image(systemName: "arrow.clockwise") }
                    .accessibilityLabel("Aktualisieren")
            }
        }
        .refreshable { await model.refresh() }
        .confirmationDialog("Zeitpläne pausieren", isPresented: $showPauseOptions, titleVisibility: .visible) {
            Button("1 Stunde") { Task { await model.pauseScheduler(minutes: 60) } }
            Button("4 Stunden") { Task { await model.pauseScheduler(minutes: 240) } }
            Button("24 Stunden") { Task { await model.pauseScheduler(minutes: 1_440) } }
            Button("Abbrechen", role: .cancel) {}
        } message: {
            Text("Manuelle Sicherungen bleiben weiterhin möglich.")
        }
        .confirmationDialog("Zeitpläne fortsetzen?", isPresented: $confirmResume, titleVisibility: .visible) {
            Button("Fortsetzen") { Task { await model.resumeScheduler() } }
            Button("Abbrechen", role: .cancel) {}
        }
    }

    private var schedulerSection: some View {
        Section("Zeitpläne") {
            let paused = model.overview?.services.scheduler.control?.paused == true
            HStack {
                Label(model.overview?.services.scheduler.configuredEnabled == false ? "Automatik deaktiviert" : paused ? "Pausiert" : "Aktiv", systemImage: paused ? "pause.circle.fill" : "calendar.badge.clock")
                Spacer()
                StatusBadge(status: model.overview?.services.scheduler.configuredEnabled == false || paused ? "warning" : model.overview?.services.scheduler.active)
            }
            if paused {
                Button("Zeitpläne fortsetzen") { confirmResume = true }
            } else {
                Button("Wartungsfenster starten") { showPauseOptions = true }
            }
        }
    }

    private var diagnosticsSection: some View {
        Section("Diagnose") {
            if let doctor = model.doctor {
                HStack {
                    Label(doctor.ok ? "Alle Prüfungen bestanden" : "Hinweise gefunden", systemImage: doctor.ok ? "checkmark.shield.fill" : "stethoscope")
                    Spacer()
                    StatusBadge(status: doctor.level)
                }
                ForEach(doctor.checks.prefix(6)) { check in
                    VStack(alignment: .leading, spacing: 3) {
                        Text(check.name ?? check.title ?? "Prüfung").font(.subheadline.weight(.semibold))
                        if let message = check.message ?? check.detail { Text(message).font(.caption).foregroundStyle(.secondary) }
                    }
                }
            }
            if let checkedAt = model.doctorLastCheckedAt {
                LabeledContent(
                    "Zuletzt geprüft",
                    value: AppFormat.date(checkedAt.timeIntervalSince1970)
                )
                .font(.caption)
                .foregroundStyle(.secondary)
            }
            Button { Task { await model.refreshDoctor() } } label: {
                HStack(spacing: 10) {
                    if model.doctorIsRefreshing { ProgressView() }
                    Label(
                        model.doctor == nil ? "Systemdiagnose ausführen" : "Erneut prüfen",
                        systemImage: "stethoscope"
                    )
                }
            }
            .disabled(model.doctorIsRefreshing)
            .accessibilityIdentifier("refreshDoctorButton")
            NavigationLink { OperationsHubView() } label: {
                Label("Betrieb & Wartung", systemImage: "wrench.and.screwdriver")
            }
        }
    }
}

struct WebAuthnSecurityView: View {
    @EnvironmentObject private var model: AppModel
    @State private var credentials: [WebAuthnCredential] = []
    @State private var isLoading = false
    @State private var isRegistering = false
    @State private var showPasswordConfirmation = false
    @State private var currentPassword = ""
    @State private var message: SecurityMessage?

    var body: some View {
        List {
            Section {
                Button { showPasswordConfirmation = true } label: {
                    HStack(spacing: 12) {
                        if isRegistering { ProgressView() }
                        Label("Passkey in der App erstellen", systemImage: "person.badge.key.fill")
                    }
                }
                .disabled(isRegistering)
                .accessibilityIdentifier("createPasskeyButton")
            } header: {
                Text("Neuer Zugang")
            } footer: {
                Text("Bestätige zuerst dein aktuelles Serverpasswort. Danach bestätigt iOS die Anlage mit Face ID oder deinem Gerätecode. Der private Schlüssel verlässt den Apple-Schlüsselbund nicht.")
            }

            Section("Registrierte Zugänge") {
                if isLoading && credentials.isEmpty {
                    HStack(spacing: 10) {
                        ProgressView()
                        Text("Zugänge werden geladen …").foregroundStyle(.secondary)
                    }
                } else if credentials.isEmpty {
                    ContentUnavailableView(
                        "Noch kein sicherer Zugang",
                        systemImage: "key.slash",
                        description: Text("Erstelle zuerst einen Passkey. Danach kannst du dich ohne Passwort anmelden.")
                    )
                } else {
                    ForEach(credentials) { credential in
                        HStack(spacing: 12) {
                            Image(systemName: credential.method == "passkey" ? "person.badge.key.fill" : "key.horizontal.fill")
                                .foregroundStyle(.green)
                                .frame(width: 24)
                            VStack(alignment: .leading, spacing: 3) {
                                Text(credential.label.isEmpty ? credentialTitle(credential) : credential.label)
                                    .font(.body.weight(.semibold))
                                Text(credentialDetails(credential))
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                            }
                            Spacer()
                            if credential.backedUp {
                                Image(systemName: "icloud.fill")
                                    .foregroundStyle(.secondary)
                                    .accessibilityLabel("Im Schlüsselbund synchronisiert")
                            }
                        }
                    }
                }
            }

            if let securityURL {
                Section {
                    Link(destination: securityURL) {
                        Label("Zugänge entfernen oder Schlüssel hinzufügen", systemImage: "safari")
                    }
                } footer: {
                    Text("Für das Entfernen eines Zugangs oder einen physischen Sicherheitsschlüssel öffnet Sicherpfad die geschützte Serververwaltung.")
                }
            }
        }
        .navigationTitle("Sichere Zugänge")
        .navigationBarTitleDisplayMode(.inline)
        .refreshable { await loadCredentials() }
        .task { await loadCredentials() }
        .onDisappear { currentPassword = "" }
        .alert("Passkey erstellen", isPresented: $showPasswordConfirmation) {
            SecureField("Aktuelles Serverpasswort", text: $currentPassword)
                .textContentType(.password)
            Button("Abbrechen", role: .cancel) { currentPassword = "" }
            Button("Bestätigen") {
                let password = currentPassword
                currentPassword = ""
                Task { await createPasskey(currentPassword: password) }
            }
            .disabled(currentPassword.isEmpty)
        } message: {
            Text("Bestätige dein aktuelles Serverpasswort, um einen neuen Zugang anzulegen.")
        }
        .alert(item: $message) { item in
            Alert(title: Text(item.title), message: Text(item.text), dismissButton: .default(Text("OK")))
        }
    }

    private var securityURL: URL? {
        guard !model.serverAddress.isEmpty,
              let baseURL = try? APIClient.normalizedServerURL(model.serverAddress) else {
            return nil
        }
        return URL(
            string: baseURL.absoluteString.trimmingCharacters(in: CharacterSet(charactersIn: "/")) + "/security"
        )
    }

    private func credentialTitle(_ credential: WebAuthnCredential) -> String {
        credential.method == "passkey" ? "Passkey" : "Sicherheitsschlüssel"
    }

    private func credentialDetails(_ credential: WebAuthnCredential) -> String {
        let type = credentialTitle(credential)
        return "\(type) · erstellt \(AppFormat.date(credential.createdAt))"
    }

    private func loadCredentials() async {
        guard !isLoading else { return }
        isLoading = true
        defer { isLoading = false }
        do {
            credentials = try await model.webAuthnCredentials()
        } catch {
            message = SecurityMessage(
                title: "Zugänge nicht geladen",
                text: error.localizedDescription
            )
        }
    }

    private func createPasskey(currentPassword: String) async {
        guard !isRegistering else { return }
        isRegistering = true
        defer { isRegistering = false }
        do {
            try await model.registerWebAuthnCredential(
                method: "passkey",
                label: "Sicherpfad iPhone",
                currentPassword: currentPassword
            )
            credentials = try await model.webAuthnCredentials()
            message = SecurityMessage(
                title: "Passkey erstellt",
                text: "Du kannst dich ab jetzt über „Mit Passkey anmelden“ verbinden."
            )
        } catch let error as ASWebAuthenticationSessionError where error.code == .canceledLogin {
            return
        } catch {
            message = SecurityMessage(
                title: "Passkey nicht erstellt",
                text: error.localizedDescription
            )
        }
    }
}

private struct SecurityMessage: Identifiable {
    let id = UUID()
    let title: String
    let text: String
}

private struct PushStatusView: View {
    @EnvironmentObject private var model: AppModel
    @State private var status: PushStatus?
    @State private var isLoading = false
    @State private var isTesting = false
    @State private var errorMessage: String?

    var body: some View {
        List {
            Section {
                Button {
                    NotificationCenter.default.post(name: .pushAuthorizationRequested, object: nil)
                } label: {
                    Label("Mitteilungen aktivieren oder prüfen", systemImage: "bell.badge")
                }
                .accessibilityHint("Zeigt zuerst, welche Fehler und Prüfhinweise gemeldet werden, und fragt danach nach der iOS-Berechtigung.")
            } header: {
                Text("Dieses iPhone")
            } footer: {
                Text("Sicherpfad informiert über Sicherungsfehler und Prüfprobleme, auch bei begrenztem Prüfumfang. Erfolgreiche Läufe werden nicht gemeldet.")
            }
            if let status {
                Section("Bereitschaft") {
                    LabeledContent("APNs-Konfiguration") {
                        StatusBadge(status: status.configured ? "ok" : "warning")
                    }
                    LabeledContent("Registrierte Geräte", value: "\(status.registeredDevices)")
                    LabeledContent("Gerätebindung", value: "\(status.deviceLeaseDays) Tage")
                    if !status.configured {
                        Label("APNs ist auf dem Server nicht vollständig eingerichtet.", systemImage: "exclamationmark.triangle")
                            .font(.caption)
                            .foregroundStyle(.orange)
                    } else if status.registeredDevices == 0 {
                        Label("Kein aktives iPhone ist registriert.", systemImage: "iphone")
                            .font(.caption)
                            .foregroundStyle(.orange)
                    }
                }
                Section("Zustellung") {
                    LabeledContent("Ausstehend", value: "\(status.outbox.pending)")
                    LabeledContent("Zugestellt", value: "\(status.outbox.sent)")
                    LabeledContent("Endgültig fehlgeschlagen", value: "\(status.outbox.failed)")
                    if let lastError = status.outbox.lastError, !lastError.isEmpty {
                        VStack(alignment: .leading, spacing: 4) {
                            Label("Letzter Zustellfehler", systemImage: "exclamationmark.triangle")
                                .font(.subheadline.weight(.semibold))
                            Text(lastError).font(.caption).textSelection(.enabled)
                            if let timestamp = status.outbox.lastErrorAt {
                                Text(AppFormat.date(timestamp)).font(.caption2).foregroundStyle(.secondary)
                            }
                        }
                        .foregroundStyle(.orange)
                    }
                }
                Section("Fehler und Hinweise") {
                    if status.events.isEmpty {
                        Text("Keine Ereignisse aktiviert").foregroundStyle(.secondary)
                    } else {
                        ForEach(status.events, id: \.self) { event in
                            Label(eventLabel(event), systemImage: "exclamationmark.bubble")
                                .foregroundStyle(event == "restore_test_warning" ? Color.orange : Color.primary)
                        }
                    }
                }
                Section {
                    Button { Task { await sendTest() } } label: {
                        HStack(spacing: 10) {
                            if isTesting { ProgressView() }
                            Label("Testmitteilung senden", systemImage: "paperplane")
                        }
                    }
                    .disabled(isTesting || !status.configured || status.registeredDevices == 0)
                } footer: {
                    Text("Der Test prüft die echte Zustellung über APNs bis zu einem registrierten Gerät.")
                }
            } else if isLoading {
                LoadingSection(label: "Push-Status wird geladen …")
            } else if let errorMessage {
                LoadFailureView(title: "Push-Status nicht geladen", message: errorMessage) {
                    Task { await load() }
                }
            }
        }
        .navigationTitle("Push-Mitteilungen")
        .navigationBarTitleDisplayMode(.inline)
        .refreshable { await load() }
        .task { await load() }
    }

    private func load() async {
        isLoading = true
        defer { isLoading = false }
        do {
            status = try await model.withCurrentClient { try await $0.getPushStatus() }
            errorMessage = nil
        } catch is CancellationError {
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    private func sendTest() async {
        isTesting = true
        defer { isTesting = false }
        do {
            let response = try await model.withCurrentClient { try await $0.testPushNotification() }
            guard response.ok else {
                errorMessage = response.error ?? "Die Testmitteilung konnte nicht gesendet werden."
                return
            }
            model.actionMessage = "Testmitteilung wurde über APNs zugestellt."
            await load()
        } catch is CancellationError {
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    private func eventLabel(_ event: String) -> String {
        switch event {
        case "sync_error": "Sicherungsfehler"
        case "check_error": "Prüffehler"
        case "restore_test_error": "Restore-Test fehlgeschlagen"
        case "restore_test_warning": "Restore-Test: Prüfumfang begrenzt"
        case "pbs_error": "PBS-Fehler"
        default: event
        }
    }
}

private struct PBSToolsView: View {
    @EnvironmentObject private var model: AppModel
    @State private var selectedTarget: PBSTarget?
    @State private var confirmAll = false
    @State private var confirmCancel = false

    var body: some View {
        List {
            if let pbs = model.pbs {
                if case let .failed(message) = model.pbsState {
                    Section {
                        LoadFailureView(title: "PBS-Status nicht aktualisiert", message: message) {
                            Task { await model.refresh() }
                        }
                    }
                }
                Section("Verbindung") {
                    LabeledContent("Status") { StatusBadge(status: pbs.enabled && pbs.clientAvailable ? "ok" : "warning") }
                    LabeledContent("Repository", value: pbs.repository.isEmpty ? "Nicht eingerichtet" : pbs.repository)
                    if !pbs.namespace.isEmpty { LabeledContent("Namespace", value: pbs.namespace) }
                }
                Section("Targets") {
                    if pbs.targets.isEmpty {
                        ContentUnavailableView("Keine PBS-Targets", systemImage: "shippingbox", description: Text("Eingerichtete Ziele erscheinen hier."))
                    } else {
                        ForEach(pbs.targets) { target in
                            Button { selectedTarget = target } label: {
                                VStack(alignment: .leading, spacing: 5) {
                                    Text(target.name).font(.headline).foregroundStyle(.primary)
                                    Text(target.paths.joined(separator: " · ")).font(.caption).foregroundStyle(.secondary).lineLimit(2)
                                    Text("Letzter Erfolg: \(AppFormat.relative(target.lastSuccess))").font(.caption).foregroundStyle(.secondary)
                                }
                            }
                            .disabled(!pbs.enabled || !pbs.clientAvailable || pbs.running)
                        }
                    }
                }
                Section {
                    if pbs.running {
                        Button("PBS-Lauf abbrechen", role: .destructive) { confirmCancel = true }
                    } else {
                        Button("Alle Targets sichern") { confirmAll = true }
                            .disabled(!pbs.enabled || !pbs.clientAvailable || pbs.targets.isEmpty)
                    }
                }
            } else {
                switch model.pbsState {
                case let .failed(message):
                    Section {
                        LoadFailureView(title: "PBS-Status nicht geladen", message: message) {
                            Task { await model.refresh() }
                        }
                    }
                default:
                    LoadingSection(label: "PBS-Status wird geladen …")
                }
            }
            Section("Konfiguration") {
                NavigationLink { PBSConfigurationView() } label: {
                    Label("PBS konfigurieren", systemImage: "slider.horizontal.3")
                }
            }
        }
        .navigationTitle("PBS")
        .navigationBarTitleDisplayMode(.inline)
        .refreshable { await model.refresh() }
        .confirmationDialog("PBS-Target sichern?", isPresented: Binding(
            get: { selectedTarget != nil },
            set: { if !$0 { selectedTarget = nil } }
        ), titleVisibility: .visible) {
            Button("Sicherung starten") {
                let name = selectedTarget?.name
                selectedTarget = nil
                Task { await model.runPBS(target: name) }
            }
            Button("Abbrechen", role: .cancel) { selectedTarget = nil }
        }
        .confirmationDialog("Alle PBS-Targets sichern?", isPresented: $confirmAll, titleVisibility: .visible) {
            Button("Sicherung starten") { Task { await model.runPBS(target: nil) } }
            Button("Abbrechen", role: .cancel) {}
        }
        .confirmationDialog("PBS-Lauf abbrechen?", isPresented: $confirmCancel, titleVisibility: .visible) {
            Button("Abbruch anfordern", role: .destructive) { Task { await model.cancelPBS() } }
            Button("Weiterlaufen lassen", role: .cancel) {}
        }
    }
}

private struct UsageRow: View {
    let title: String
    let value: Double?
    let detail: String
    let symbol: String

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Label(title, systemImage: symbol)
                Spacer()
                Text(value.map { "\($0.formatted(.number.precision(.fractionLength(0)))) %" } ?? "Nicht verfügbar")
            }
            if let value {
                ProgressView(value: min(max(value, 0), 100), total: 100)
                    .tint(value >= 90 ? .red : value >= 75 ? .orange : .green)
                Text(detail).font(.caption).foregroundStyle(.secondary)
            } else {
                Text("Messwert nicht vom Server geliefert")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
        .padding(.vertical, 4)
        .accessibilityElement(children: .combine)
    }
}

struct DeviceSessionsView: View {
    @EnvironmentObject private var model: AppModel
    @State private var sessions: [DeviceSession] = []
    @State private var idleTimeoutSeconds = 0
    @State private var isLoading = false
    @State private var busySessionID: String?
    @State private var confirmRevokeOthers = false
    @State private var message: SecurityMessage?

    var body: some View {
        List {
            if idleTimeoutSeconds > 0 {
                Section("Sitzungsschutz") {
                    LabeledContent(
                        "Inaktivitäts-Timeout",
                        value: "\(idleTimeoutSeconds / 60) Min."
                    )
                }
            }
            Section("Angemeldete Geräte") {
                if isLoading && sessions.isEmpty {
                    HStack(spacing: 10) {
                        ProgressView()
                        Text("Sitzungen werden geladen …").foregroundStyle(.secondary)
                    }
                } else if sessions.isEmpty {
                    Text("Keine aktiven Gerätesitzungen gemeldet.")
                        .foregroundStyle(.secondary)
                } else {
                    ForEach(sessions) { session in
                        VStack(alignment: .leading, spacing: 6) {
                            HStack {
                                Text(session.device).font(.headline)
                                Spacer()
                                if session.current {
                                    Text("Aktuelles Gerät")
                                        .font(.caption.weight(.semibold))
                                        .padding(.horizontal, 8)
                                        .padding(.vertical, 3)
                                        .background(.green.opacity(0.16), in: Capsule())
                                        .foregroundStyle(.green)
                                }
                            }
                            Text(
                                "\(session.ip.isEmpty ? "Unbekannte IP" : session.ip) · Zuletzt aktiv \(AppFormat.date(session.lastSeen))"
                            )
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            if !session.current {
                                Button(role: .destructive) {
                                    Task { await revoke(sid: session.sid) }
                                } label: {
                                    if busySessionID == session.sid {
                                        ProgressView()
                                    } else {
                                        Label("Gerät abmelden", systemImage: "rectangle.portrait.and.arrow.right")
                                    }
                                }
                                .font(.subheadline)
                                .disabled(busySessionID != nil)
                            }
                        }
                        .padding(.vertical, 4)
                    }
                }
            }
            if sessions.count > 1 {
                Section {
                    Button(role: .destructive) {
                        confirmRevokeOthers = true
                    } label: {
                        Label("Alle anderen Geräte abmelden", systemImage: "xmark.shield")
                    }
                    .disabled(busySessionID != nil)
                } footer: {
                    Text("Deine aktuelle Sitzung auf diesem Gerät bleibt angemeldet.")
                }
            }
        }
        .sicherpfadGlassScreen()
        .navigationTitle("Gerätesitzungen")
        .toolbar {
            ToolbarItem(placement: .topBarTrailing) {
                Button { Task { await loadSessions() } } label: {
                    Image(systemName: "arrow.clockwise")
                }
                .disabled(isLoading)
                .accessibilityLabel("Aktualisieren")
            }
        }
        .task { await loadSessions() }
        .refreshable { await loadSessions() }
        .confirmationDialog(
            "Andere Geräte abmelden",
            isPresented: $confirmRevokeOthers,
            titleVisibility: .visible
        ) {
            Button("Alle anderen abmelden", role: .destructive) {
                Task { await revokeOthers() }
            }
            Button("Abbrechen", role: .cancel) {}
        } message: {
            Text("Alle übrigen angemeldeten Browser und Geräte werden sofort getrennt.")
        }
        .alert(item: $message) { item in
            Alert(
                title: Text(item.title),
                message: Text(item.text),
                dismissButton: .default(Text("OK"))
            )
        }
    }

    private func loadSessions() async {
        guard !isLoading else { return }
        isLoading = true
        defer { isLoading = false }
        do {
            let response = try await model.activeDeviceSessions()
            sessions = response.sessions
            idleTimeoutSeconds = response.idleTimeoutSeconds
        } catch {
            message = SecurityMessage(
                title: "Sitzungen nicht geladen",
                text: error.localizedDescription
            )
        }
    }

    private func revoke(sid: String) async {
        busySessionID = sid
        defer { busySessionID = nil }
        do {
            _ = try await model.revokeDeviceSession(sid: sid)
            await loadSessions()
        } catch {
            message = SecurityMessage(
                title: "Abmelden fehlgeschlagen",
                text: error.localizedDescription
            )
        }
    }

    private func revokeOthers() async {
        busySessionID = "others"
        defer { busySessionID = nil }
        do {
            let result = try await model.revokeOtherDeviceSessions()
            await loadSessions()
            message = SecurityMessage(
                title: "Andere Geräte abgemeldet",
                text: "\(result.revokedCount) Sitzung(en) wurden beendet."
            )
        } catch {
            message = SecurityMessage(
                title: "Abmelden fehlgeschlagen",
                text: error.localizedDescription
            )
        }
    }
}
