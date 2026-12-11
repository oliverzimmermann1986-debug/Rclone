import SwiftUI

struct DashboardView: View {
    @EnvironmentObject private var model: AppModel
    @Binding var showingSettings: Bool
    @State private var confirmCancel = false
    @State private var selectedProtectionPath: StoragePair?
    @State private var showingAssessment = false
    @State private var showingIncidents = false

    var body: some View {
        List {
            Section {
                NavigationLink { ServerOverviewView() } label: {
                    Label("Alle Server", systemImage: "server.rack")
                }
            }
            .sicherpfadGlassListRow()
            if let lockdown = model.lockdownStatus, lockdown.active {
                Section {
                    NavigationLink {
                        LockdownControlView()
                    } label: {
                        HStack(alignment: .top, spacing: 12) {
                            Image(systemName: "hand.raised.fill")
                                .font(.title3)
                                .foregroundStyle(.white)
                                .frame(width: 36, height: 36)
                                .background(.red, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                                .shadow(color: .red.opacity(0.45), radius: 8, y: 3)
                                .accessibilityHidden(true)
                            VStack(alignment: .leading, spacing: 4) {
                                Text("NOTFALL-LOCKDOWN AKTIV")
                                    .font(.subheadline.weight(.bold))
                                    .foregroundStyle(.red)
                                Text(
                                    lockdown.reason?.isEmpty == false
                                        ? (lockdown.reason ?? "")
                                        : "Alle Sicherungen und Zeitpläne sind gesperrt."
                                )
                                .font(.caption)
                                .foregroundStyle(.primary)
                                Text("Tippen, um den Lockdown zu prüfen oder aufzuheben.")
                                    .font(.caption2)
                                    .foregroundStyle(.secondary)
                            }
                        }
                        .padding(.vertical, 4)
                    }
                    .sicherpfadGlassListRow(accent: .red)
                    .accessibilityLabel("Notfall-Lockdown aktiv. \(lockdown.reason ?? "Alle Sicherungen und Zeitpläne sind gesperrt.") Tippen zum Verwalten.")
                }
            }
            if let overview = model.overview {
                Section {
                    statusSummary(overview)
                }

                if model.progress?.running == true {
                    Section("Aktiver Lauf") {
                        liveProgress
                    }
                    .sicherpfadGlassListRow(accent: model.progressIsStale ? .orange : .blue)
                }

                if model.batchIsRunning || !model.batchDefinitions.isEmpty {
                    Section(model.batchIsRunning ? "Job-Batch läuft" : "Letzter Job-Batch") {
                        ForEach(model.batchDefinitions) { definition in
                            HStack {
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(definition.definitionName)
                                    if let jobID = definition.jobID {
                                        Text("Lauf #\(jobID)")
                                            .font(.caption)
                                            .foregroundStyle(.secondary)
                                    }
                                }
                                Spacer()
                                StatusBadge(status: definition.state)
                            }
                            .accessibilityElement(children: .combine)
                        }
                    }
                    .sicherpfadGlassListRow()
                }

                if !protectionIncidents(for: overview).isEmpty {
                    Section("Vorfälle") {
                        Button { showingIncidents = true } label: {
                            IncidentCenterRow(incidents: protectionIncidents(for: overview))
                        }
                        .buttonStyle(.plain)
                    }
                    .sicherpfadGlassListRow(accent: .orange)
                }

                Section("Direkt vom iPhone") {
                    NavigationLink { DeviceVaultView() } label: {
                        HStack(spacing: 13) {
                            Image(systemName: "iphone.and.arrow.forward")
                                .font(.title3)
                                .foregroundStyle(.green)
                                .frame(width: 36, height: 36)
                                .background(.green.opacity(0.18), in: RoundedRectangle(cornerRadius: 11, style: .continuous))
                                .overlay {
                                    RoundedRectangle(cornerRadius: 11, style: .continuous)
                                        .strokeBorder(Color.white.opacity(0.42), lineWidth: 0.8)
                                }
                                .shadow(color: .green.opacity(0.32), radius: 8, y: 3)
                            VStack(alignment: .leading, spacing: 3) {
                                Text("Geräte-Vault").font(.body.weight(.semibold))
                                Text("Fotos und Dateien verifiziert in deinen Schutzpfad legen")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                            }
                        }
                    }
                }
                .sicherpfadGlassListRow()

                Section {
                    if let pairs = model.storage?.pairs, !pairs.isEmpty {
                        ForEach(SourceFolderGroup.group(pairs)) { group in
                            if group.pairs.count > 1 {
                                GroupedSourceCopyCard(
                                    group: group,
                                    isMeasuring: model.storageSizesAreLoading,
                                    isRestoreTesting: { model.isRestoreTestRunning(for: $0) },
                                    onSelectPair: { selectedProtectionPath = $0 }
                                )
                            } else if let pair = group.pairs.first {
                                CopyListRow(
                                    pair: pair,
                                    isMeasuring: model.storageSizesAreLoading,
                                    isRestoreTesting: model.isRestoreTestRunning(for: pair.name)
                                ) {
                                    selectedProtectionPath = pair
                                }
                            }
                        }
                    } else if let configured = model.config?.backup.pairs, !configured.isEmpty {
                        ForEach(configured) { pair in
                            ConfiguredCopyListRow(pair: pair, isMeasuring: model.storageSizesAreLoading)
                        }
                        if case .failed = model.storageState {
                            Label("Dateizahlen und Größen sind vorübergehend nicht verfügbar.", systemImage: "info.circle")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                    } else {
                        switch model.storageState {
                        case .loaded:
                            ContentUnavailableView(
                                "Keine Datenwege",
                                systemImage: "arrow.left.arrow.right",
                                description: Text("Eingerichtete Kopien erscheinen hier.")
                            )
                        case let .failed(message):
                            LoadFailureView(title: "Kopien nicht geladen", message: message) {
                                Task { await model.refresh() }
                            }
                        default:
                            LoadingSection(label: "Kopien werden geladen …")
                        }
                    }
                    StorageMeasurementStateView(state: model.storageSizeState)
                } header: {
                    HStack {
                        Text("Kopien")
                        Spacer()
                        if model.storageSizesAreLoading {
                            ProgressView()
                                .controlSize(.small)
                                .accessibilityLabel("Dateizahlen und Größen werden gemessen")
                        } else {
                            Button {
                                Task { await model.refreshStorageSizes() }
                            } label: {
                                Label("Größen neu messen", systemImage: "arrow.clockwise")
                                    .labelStyle(.iconOnly)
                            }
                            .disabled(model.isRefreshing)
                            .accessibilityLabel("Dateizahlen und Größen neu messen")
                        }
                    }
                } footer: {
                    if model.storage?.pairs.isEmpty == false {
                        Text("Datenweg antippen, um Größenvergleich und Dateitypen zu sehen.")
                    }
                }
                .sicherpfadGlassListRow()

                if let last = overview.jobs.last {
                    Section("Letzter Lauf") {
                        NavigationLink { RunDetailView(job: last) } label: {
                            HStack(spacing: 12) {
                                Image(systemName: "clock.arrow.circlepath")
                                    .font(.title3)
                                    .foregroundStyle(StatusStyle.color(for: last.effectiveStatus))
                                    .frame(width: 28)
                                VStack(alignment: .leading, spacing: 3) {
                                    Text(AppFormat.date(last.startedAt))
                                        .font(.body.weight(.medium))
                                    Text("Lauf #\(last.id)\(last.isDryRun ? " · Probelauf" : "")")
                                        .font(.caption)
                                        .foregroundStyle(.secondary)
                                }
                                Spacer()
                                StatusBadge(status: last.effectiveStatus)
                            }
                        }
                    }
                    .sicherpfadGlassListRow()
                }
            } else {
                switch model.overviewState {
                case let .failed(message):
                    LoadFailureView(title: "Lage nicht geladen", message: message) {
                        Task { await model.refresh() }
                    }
                    .sicherpfadGlassListRow()
                default:
                    LoadingSection(label: "Lage wird geladen …")
                        .sicherpfadGlassListRow()
                }
            }
        }
        .listStyle(.insetGrouped)
        .sicherpfadGlassScreen()
        .navigationTitle("Lage")
        .toolbar {
            ToolbarItem(placement: .topBarLeading) {
                SettingsButton(showingSettings: $showingSettings)
            }
        }
        .refreshable { await model.refresh() }
        .confirmationDialog("Lauf abbrechen?", isPresented: $confirmCancel, titleVisibility: .visible) {
            Button("Abbruch anfordern", role: .destructive) {
                Task { _ = await model.cancelBackup() }
            }
            Button("Weiterlaufen lassen", role: .cancel) {}
        } message: {
            Text("Bereits übertragene Dateien bleiben bestehen.")
        }
        .sheet(item: $selectedProtectionPath) { pair in
            NavigationStack { ProtectionPathDetailView(pair: pair) }
                .presentationDetents([.medium, .large])
                .presentationDragIndicator(.visible)
        }
        .sheet(isPresented: $showingAssessment) {
            if let overview = model.overview {
                NavigationStack { ProtectionAssessmentView(assessment: assessment(for: overview)) }
                    .presentationDetents([.medium, .large])
                    .presentationDragIndicator(.visible)
            }
        }
        .sheet(isPresented: $showingIncidents) {
            if let overview = model.overview {
                NavigationStack { IncidentCenterView(incidents: protectionIncidents(for: overview)) }
                    .presentationDetents([.medium, .large])
                    .presentationDragIndicator(.visible)
            }
        }
        .task {
            while !Task.isCancelled {
                await model.refreshProgress()
                try? await Task.sleep(for: .seconds(5))
            }
        }
    }

    private func statusSummary(_ overview: OverviewResponse) -> some View {
        let level = protectionLevel(for: overview)
        let assessment = assessment(for: overview)
        return Button { showingAssessment = true } label: {
            ProtectionStatusCard(
                level: level,
                score: assessment.score,
                hostname: overview.system.hostname,
                generatedAt: overview.generatedAt,
                activePaths: overview.pairs.enabled,
                totalPaths: overview.pairs.total,
                scheduledPaths: overview.pairs.scheduled,
                restoreProof: restoreProofMetric,
                nextAction: nextProtectionAction(for: overview, level: level)
            )
        }
        .buttonStyle(.plain)
        .accessibilityHint("Öffnet die nachvollziehbare Zusammensetzung des Vertrauensscores.")
        .listRowInsets(EdgeInsets())
        .listRowBackground(Color.clear)
    }

    private func assessment(for overview: OverviewResponse) -> ProtectionAssessment {
        ProtectionAssessment(overview: overview, storage: model.storage, config: model.config)
    }

    private func protectionIncidents(for overview: OverviewResponse) -> [ProtectionIncident] {
        ProtectionIncident.collect(overview: overview, storage: model.storage)
    }

    private func protectionLevel(for overview: OverviewResponse) -> ProtectionLevel {
        let enabledStoragePairs = (model.storage?.pairs ?? []).filter(\.enabled)
        if overview.alerts.contains(where: { $0.level.lowercased() == "error" }) { return .error }
        if enabledStoragePairs.contains(where: { $0.restoreEvidence?.state == "failed" }) { return .error }
        if overview.pairs.health.contains(where: { $0.hasFailure }) {
            return .error
        }
        if !overview.services.scheduler.configuredEnabled || overview.services.scheduler.control?.paused == true { return .warning }
        if overview.alerts.contains(where: { ["warn", "warning"].contains($0.level.lowercased()) }) { return .warning }
        if overview.pairs.health.contains(where: { $0.overdue == true }) { return .warning }
        if enabledStoragePairs.contains(where: { $0.restoreEvidence?.isCurrent != true }) { return .warning }
        if overview.pairs.total == 0 || overview.pairs.scheduled == 0 || overview.jobs.lastSuccess == nil { return .warning }
        return .ok
    }

    private func nextProtectionAction(for overview: OverviewResponse, level: ProtectionLevel) -> String {
        let enabledStoragePairs = (model.storage?.pairs ?? []).filter(\.enabled)
        if let alert = overview.alerts.first(where: { $0.level.lowercased() == "error" }) {
            return alert.message
        }
        if let pair = enabledStoragePairs.first(where: { $0.restoreEvidence?.state == "failed" }) {
            return "Restore-Nachweis für \(pair.name) fehlgeschlagen. Befund öffnen und erneut prüfen."
        }
        if let pair = overview.pairs.health.first(where: {
            $0.hasFailure
        }) {
            return "Datenweg \(pair.name) prüfen und den fehlgeschlagenen Lauf erneut starten."
        }
        if let alert = overview.alerts.first(where: { ["warn", "warning"].contains($0.level.lowercased()) }) {
            return alert.message
        }
        if !overview.services.scheduler.configuredEnabled { return "Automatik deaktiviert. Zeitpläne starten keine Sicherungen." }
        if overview.services.scheduler.control?.paused == true { return "Automatik pausiert. Wartungsfenster prüfen oder Zeitpläne fortsetzen." }
        if let pair = overview.pairs.health.first(where: { $0.overdue == true }) {
            return "Datenweg \(pair.name) ist überfällig. Zeitplan oder Serverzustand prüfen."
        }
        if let pair = enabledStoragePairs.first(where: { $0.restoreEvidence?.isCurrent != true }) {
            return "Wiederherstellbarkeit von \(pair.name) mit einer aktuellen Stichprobe nachweisen."
        }
        if overview.pairs.total == 0 { return "Ersten Datenweg zwischen Quelle und Ziel anlegen." }
        if overview.pairs.scheduled == 0 { return "Einen Job mit Zeitplan anlegen, damit der Schutz automatisch läuft." }
        if overview.jobs.lastSuccess == nil { return "Ersten Sicherungslauf starten und das Ergebnis verifizieren." }
        if level == .ok { return "Schutz aktiv. Die eingerichteten Datenwege werden planmäßig überwacht." }
        return "Hinweise prüfen, bevor der nächste Sicherungslauf startet."
    }

    private var restoreProofMetric: String {
        guard let allPairs = model.storage?.pairs else { return "–" }
        let pairs = allPairs.filter(\.enabled)
        let evidence = pairs.compactMap(\.restoreEvidence)
        guard !evidence.isEmpty else { return "–" }
        return "\(evidence.filter { $0.isCurrent }.count)/\(pairs.count)"
    }

    private var liveProgress: some View {
        VStack(alignment: .leading, spacing: 13) {
            HStack {
                Label(
                    model.progressIsStale ? "Status veraltet" : "Sicherung läuft",
                    systemImage: model.progressIsStale ? "wifi.exclamationmark" : "arrow.triangle.2.circlepath"
                )
                    .font(.headline)
                    .foregroundStyle(model.progressIsStale ? .orange : .blue)
                Spacer()
                Text(AppFormat.elapsed(Double(model.progress?.elapsedSeconds ?? 0)))
                    .font(.caption.monospacedDigit())
                    .foregroundStyle(.secondary)
            }

            if model.progressIsStale {
                Text("Der Server antwortet seit mehreren Prüfungen nicht. Die folgenden Werte stammen von der letzten erfolgreichen Abfrage\(progressLastCheckedSuffix).")
                    .font(.caption)
                    .foregroundStyle(.orange)
            }

            let total = max(model.progress?.totalPairs ?? 0, 1)
            let done = model.progress?.donePairs ?? 0
            ProgressView(value: Double(done), total: Double(total))
                .tint(model.progressIsStale ? .orange : .blue)

            ForEach(model.progress?.pairs ?? []) { pair in
                HStack {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(pair.name)
                            .font(.subheadline.weight(.semibold))
                        Text([pair.transferred, pair.speed].compactMap { $0 }.joined(separator: " · "))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                        if let lastProgress = pair.lastProgressAt {
                            Text("Letzter echter Fortschritt: \(AppFormat.relative(lastProgress))")
                                .font(.caption2)
                                .foregroundStyle(.secondary)
                        }
                        if let stallTimeout = pair.stallTimeoutSeconds, stallTimeout > 0 {
                            Text("Stillstands-Watchdog: \(AppFormat.elapsed(Double(stallTimeout)))")
                                .font(.caption2)
                                .foregroundStyle(.secondary)
                        }
                        if let maxRuntime = pair.maxRuntimeSeconds, maxRuntime > 0 {
                            Text("Maximale Laufzeit: \(AppFormat.elapsed(Double(maxRuntime)))")
                                .font(.caption2)
                                .foregroundStyle(.secondary)
                        }
                    }
                    Spacer()
                    if let percent = pair.percent {
                        Text(percent / 100, format: .percent.precision(.fractionLength(0)))
                            .font(.caption.monospacedDigit())
                    } else {
                        StatusBadge(status: pair.status)
                    }
                }
            }

            Button("Lauf abbrechen", role: .destructive) {
                confirmCancel = true
            }
            .font(.subheadline.weight(.medium))
        }
        .padding(.vertical, 4)
    }

    private var progressLastCheckedSuffix: String {
        guard let date = model.progressLastSuccessAt else { return "" }
        return " (\(AppFormat.relative(date.timeIntervalSince1970)))"
    }
}

private enum ProtectionLevel: Equatable {
    case ok, warning, error

    var title: String {
        switch self {
        case .ok: "Bereit"
        case .warning: "Prüfen"
        case .error: "Handeln"
        }
    }

    var color: Color {
        switch self {
        case .ok: .green
        case .warning: .orange
        case .error: .red
        }
    }

    var symbol: String {
        switch self {
        case .ok: "checkmark"
        case .warning: "exclamationmark"
        case .error: "exclamationmark"
        }
    }
}

private struct ProtectionStatusCard: View {
    let level: ProtectionLevel
    let score: Int
    let hostname: String
    let generatedAt: Double
    let activePaths: Int
    let totalPaths: Int
    let scheduledPaths: Int
    let restoreProof: String
    let nextAction: String

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack(alignment: .center, spacing: 15) {
                DataPathSignatureMark(color: level.color)
                    .frame(width: 66, height: 66)
                    .accessibilityHidden(true)

                VStack(alignment: .leading, spacing: 4) {
                    Text("SCHUTZSTATUS")
                        .font(.caption2.weight(.bold))
                        .tracking(1.3)
                        .foregroundStyle(.secondary)
                    Text(level.title)
                        .font(.largeTitle.bold())
                        .foregroundStyle(level.color)
                    Text("\(hostname) · \(AppFormat.relative(generatedAt))")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
                Spacer(minLength: 0)
                VStack(alignment: .trailing, spacing: 1) {
                    Text("\(score)")
                        .font(.title2.monospacedDigit().bold())
                        .contentTransition(.numericText())
                    Text("VON 100")
                        .font(.caption2.bold())
                        .tracking(0.7)
                        .foregroundStyle(.secondary)
                }
            }

            HStack(spacing: 0) {
                protectionMetric(
                    value: "\(activePaths)/\(totalPaths)",
                    label: "Datenwege",
                    symbol: "point.3.connected.trianglepath.dotted"
                )
                Divider().frame(height: 38)
                protectionMetric(
                    value: "\(scheduledPaths)",
                    label: "Geplant",
                    symbol: "calendar.badge.clock"
                )
                Divider().frame(height: 38)
                protectionMetric(
                    value: restoreProof,
                    label: "Restore",
                    symbol: "arrow.counterclockwise.circle"
                )
            }

            HStack(alignment: .top, spacing: 10) {
                Image(systemName: level.symbol)
                    .font(.caption.bold())
                    .foregroundStyle(level.color)
                    .frame(width: 22, height: 22)
                    .background(level.color.opacity(0.14), in: Circle())
                VStack(alignment: .leading, spacing: 3) {
                    Text(level == .ok ? "Nächster Check" : "Nächster Schritt")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(.secondary)
                    Text(nextAction)
                        .font(.subheadline.weight(.medium))
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
        }
        .padding(20)
        .sicherpfadGlassCard(cornerRadius: 28, accent: level.color, prominent: true)
        .accessibilityElement(children: .combine)
        .accessibilityLabel("Schutzstatus \(level.title). Vertrauensscore \(score) von 100. \(activePaths) von \(totalPaths) Datenwegen aktiv. \(nextAction)")
    }

    private func protectionMetric(value: String, label: String, symbol: String) -> some View {
        VStack(spacing: 3) {
            Image(systemName: symbol)
                .font(.caption)
                .foregroundStyle(level.color)
            Text(value)
                .font(.subheadline.weight(.semibold))
                .lineLimit(1)
                .minimumScaleFactor(0.72)
            Text(label)
                .font(.caption2)
                .foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity)
    }
}

private struct IncidentCenterRow: View {
    let incidents: [ProtectionIncident]

    var body: some View {
        HStack(spacing: 12) {
            Image(systemName: hasErrors ? "exclamationmark.octagon.fill" : "exclamationmark.triangle.fill")
                .font(.title3)
                .foregroundStyle(hasErrors ? .red : .orange)
                .frame(width: 30)
            VStack(alignment: .leading, spacing: 3) {
                Text("Vorfallszentrale")
                    .font(.body.weight(.medium))
                Text(summary)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
            }
            Spacer()
            Text("\(incidents.count)")
                .font(.subheadline.monospacedDigit().weight(.semibold))
                .foregroundStyle(hasErrors ? .red : .orange)
                .padding(.horizontal, 10)
                .padding(.vertical, 5)
                .sicherpfadGlassBadge(color: hasErrors ? .red : .orange)
            Image(systemName: "chevron.right")
                .font(.caption.bold())
                .foregroundStyle(.tertiary)
        }
        .accessibilityElement(children: .combine)
        .accessibilityHint("Öffnet Ursachen und sichere nächste Schritte.")
    }

    private var hasErrors: Bool { incidents.contains { $0.severity == "error" } }
    private var summary: String {
        guard let first = incidents.first else { return "Keine offenen Vorfälle" }
        return "\(first.category): \(first.message)"
    }
}

private struct DataPathSignatureMark: View {
    let color: Color

    var body: some View {
        ZStack {
            Circle()
                .fill(.ultraThinMaterial)
            Circle()
                .fill(color.opacity(0.18))
            Circle()
                .strokeBorder(
                    LinearGradient(
                        colors: [Color.white.opacity(0.75), color.opacity(0.55)],
                        startPoint: .topLeading,
                        endPoint: .bottomTrailing
                    ),
                    lineWidth: 1.25
                )
            DataPathSignatureShape()
                .stroke(
                    .primary.opacity(0.86),
                    style: StrokeStyle(lineWidth: 5, lineCap: .round, lineJoin: .round)
                )
                .padding(12)
            Circle()
                .fill(color)
                .frame(width: 9, height: 9)
                .offset(x: 8, y: 4)
                .shadow(color: color.opacity(0.65), radius: 5)
        }
        .shadow(color: color.opacity(0.28), radius: 12, y: 4)
    }
}

private struct DataPathSignatureShape: Shape {
    func path(in rect: CGRect) -> Path {
        var path = Path()
        func point(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
            CGPoint(x: rect.minX + rect.width * x, y: rect.minY + rect.height * y)
        }

        path.move(to: point(0.84, 0.16))
        path.addLine(to: point(0.47, 0.16))
        path.addCurve(
            to: point(0.47, 0.84),
            control1: point(0.10, 0.16),
            control2: point(0.10, 0.84)
        )
        path.addLine(to: point(0.72, 0.84))

        path.move(to: point(0.84, 0.34))
        path.addLine(to: point(0.52, 0.34))
        path.addCurve(
            to: point(0.52, 0.70),
            control1: point(0.29, 0.34),
            control2: point(0.29, 0.70)
        )
        path.addLine(to: point(0.66, 0.70))

        path.move(to: point(0.78, 0.48))
        path.addLine(to: point(0.58, 0.48))
        path.addCurve(
            to: point(0.58, 0.58),
            control1: point(0.48, 0.48),
            control2: point(0.48, 0.58)
        )
        path.addLine(to: point(0.62, 0.58))
        return path
    }
}

private struct ConfiguredCopyListRow: View {
    let pair: PairConfig
    let isMeasuring: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 11) {
            HStack {
                Text(pair.name).font(.headline)
                Spacer()
                Text(pair.enabled ? "Aktiv" : "Pausiert")
                    .font(.caption)
                    .foregroundStyle(pair.enabled ? .green : .secondary)
            }
            endpoint(path: pair.local, isSource: pair.direction != "pull")
            endpoint(path: pair.remote, isSource: pair.direction == "pull")
        }
        .padding(.vertical, 5)
    }

    private func endpoint(path: String, isSource: Bool) -> some View {
        StorageEndpointMeasurementRow(
            symbol: path.hasPrefix("/") ? "folder.fill" : "icloud.fill",
            title: path.hasPrefix("/") ? "Lokal" : "Cloud",
            path: path, size: nil,
            context: .init(isLocal: path.hasPrefix("/"), isSource: isSource, isBidirectional: pair.direction == "bisync"),
            isMeasuring: isMeasuring
        )
    }
}

private struct CopyListRow: View {
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize
    let pair: StoragePair
    let isMeasuring: Bool
    let isRestoreTesting: Bool
    let onOpen: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 11) {
            Button(action: onOpen) {
                VStack(alignment: .leading, spacing: 6) {
                    HStack(alignment: .top) {
                        Text(pair.name)
                            .font(.headline)
                            .fixedSize(horizontal: false, vertical: true)
                        Spacer(minLength: 8)
                        Image(systemName: "chevron.right")
                            .font(.caption.weight(.semibold))
                            .foregroundStyle(.tertiary)
                            .accessibilityHidden(true)
                    }
                    if dynamicTypeSize.isAccessibilitySize {
                        VStack(alignment: .leading, spacing: 5) {
                            lastSyncLabel
                            RestoreEvidenceBadge(evidence: pair.restoreEvidence, isRunning: isRestoreTesting)
                        }
                    } else {
                        HStack(alignment: .top) {
                            lastSyncLabel
                            Spacer(minLength: 8)
                            RestoreEvidenceBadge(evidence: pair.restoreEvidence, isRunning: isRestoreTesting)
                        }
                    }
                }
                .frame(minHeight: 44)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityHint("Öffnet Statistiken, Schutzpfad und Restore-Nachweis.")

            endpoint(path: pair.local, size: localSize)
            endpoint(path: pair.remote ?? "–", size: remoteSize)
        }
        .padding(.vertical, 5)
    }

    private var localSize: PathSize? {
        pair.source == pair.local ? pair.sourceSize : pair.targetSize
    }

    private var remoteSize: PathSize? {
        pair.source == pair.remote ? pair.sourceSize : pair.targetSize
    }

    private var lastSyncLabel: some View {
        Text(pair.lastSync.map { AppFormat.relative($0) } ?? "Kein Erfolgsnachweis")
            .font(.caption)
            .foregroundStyle(.secondary)
            .fixedSize(horizontal: false, vertical: true)
            .accessibilityLabel(StorageMeasurementPresentation.missingSuccessNote(lastSync: pair.lastSync)
                ?? "Letzte erfolgreiche Sicherung: \(AppFormat.relative(pair.lastSync))")
    }

    private func endpoint(path: String, size: PathSize?) -> some View {
        StorageEndpointMeasurementRow(
            symbol: path.hasPrefix("/") ? "folder.fill" : "icloud.fill",
            title: path.hasPrefix("/") ? "Lokal" : "Cloud",
            path: path, size: size, context: .init(path: path, pair: pair), isMeasuring: isMeasuring
        )
    }
}

struct StorageEndpointMeasurementRow: View {
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize
    @ScaledMetric(relativeTo: .subheadline) private var symbolWidth: CGFloat = 24
    @State private var showingDetails = false
    let symbol: String
    let title: String
    let path: String
    let size: PathSize?
    let context: StorageMeasurementPresentation.Context
    let isMeasuring: Bool

    init(symbol: String, title: String, path: String, size: PathSize?, context: StorageMeasurementPresentation.Context, isMeasuring: Bool = false) {
        self.symbol = symbol
        self.title = title
        self.path = path
        self.size = size
        self.context = context
        self.isMeasuring = isMeasuring
    }

    private var presentation: StorageMeasurementPresentation {
        StorageMeasurementPresentation(size: size, context: context, isMeasuring: isMeasuring)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            if dynamicTypeSize.isAccessibilitySize {
                VStack(alignment: .leading, spacing: 8) {
                    identity
                    measurements
                }
            } else {
                HStack(alignment: .top, spacing: 10) {
                    identity.layoutPriority(1)
                    Spacer(minLength: 8)
                    measurements
                }
            }
            if let message = presentation.message {
                noteLayout {
                    Label(message, systemImage: "exclamationmark.triangle")
                        .font(.footnote)
                        .foregroundStyle(.primary)
                        .fixedSize(horizontal: false, vertical: true)
                        .layoutPriority(1)
                    if presentation.hasDetails {
                        Button { showingDetails = true } label: {
                            Text("Details")
                                .font(.footnote.weight(.medium))
                                .lineLimit(1)
                                .fixedSize(horizontal: true, vertical: true)
                                .frame(minWidth: 44, minHeight: 44)
                                .contentShape(Rectangle())
                        }
                        .buttonStyle(.borderless)
                        .accessibilityLabel("Messdetails für \(title) öffnen")
                        .accessibilityHint("Zeigt Messzeitpunkt und die technische Meldung des Servers.")
                    }
                }
            }
        }
        .sheet(isPresented: $showingDetails) {
            StorageMeasurementDetailsView(title: title, path: path, presentation: presentation)
                .presentationDetents([.large])
                .presentationDragIndicator(.visible)
        }
    }

    private var noteLayout: AnyLayout {
        dynamicTypeSize.isAccessibilitySize
            ? AnyLayout(VStackLayout(alignment: .leading, spacing: 4))
            : AnyLayout(HStackLayout(alignment: .top, spacing: 8))
    }

    private var identity: some View {
        HStack(alignment: .top, spacing: 10) {
            Image(systemName: symbol)
                .font(.subheadline)
                .foregroundStyle(.secondary)
                .fixedSize()
                .frame(width: symbolWidth, alignment: .leading)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(.caption.weight(.medium)).foregroundStyle(.secondary)
                Text(path)
                    .font(.subheadline)
                    .lineLimit(dynamicTypeSize.isAccessibilitySize ? nil : 1)
                    .truncationMode(.middle)
            }
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(title), \(path)")
    }

    private var measurements: some View {
        VStack(alignment: dynamicTypeSize.isAccessibilitySize ? .leading : .trailing, spacing: 2) {
            Text("\(AppFormat.count(presentation.count)) Dateien")
                .font(.subheadline.weight(.semibold))
            Text(AppFormat.bytes(presentation.bytes))
                .font(.caption)
                .foregroundStyle(.secondary)
            Text(presentation.freshnessLabel)
                .font(.caption)
                .foregroundStyle(presentation.isWarning ? .orange : .secondary)
        }
        .fixedSize(horizontal: !dynamicTypeSize.isAccessibilitySize, vertical: true)
        .accessibilityElement(children: .combine)
        .accessibilityValue(presentation.measuredAt.map { "Messzeitpunkt: \(AppFormat.date($0))" } ?? "Messzeitpunkt unbekannt")
    }
}

private struct StorageMeasurementDetailsView: View {
    @Environment(\.dismiss) private var dismiss
    let title: String
    let path: String
    let presentation: StorageMeasurementPresentation

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 20) {
                    VStack(alignment: .leading, spacing: 5) {
                        Text(title).font(.headline)
                        Text(path).font(.body).textSelection(.enabled)
                    }
                    if let message = presentation.message {
                        Label(message, systemImage: "exclamationmark.triangle")
                            .font(.body)
                    }
                    VStack(alignment: .leading, spacing: 5) {
                        Text(presentation.freshnessLabel).font(.headline)
                        Text("\(AppFormat.count(presentation.count)) Dateien · \(AppFormat.bytes(presentation.bytes))")
                        Text(presentation.measuredAt.map { "Messzeitpunkt: \(AppFormat.date($0))" } ?? "Messzeitpunkt unbekannt")
                            .foregroundStyle(.secondary)
                    }
                    VStack(alignment: .leading, spacing: 8) {
                        Text("Technische Meldung").font(.headline)
                        Text(presentation.technicalDetails ?? "Der Server hat keine weitere technische Meldung geliefert.")
                            .font(.body.monospaced())
                            .textSelection(.enabled)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding()
            }
            .navigationTitle("Messdetails")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button { dismiss() } label: {
                        Text("Fertig").frame(minWidth: 44, minHeight: 44)
                    }
                    .accessibilityLabel("Messdetails schließen")
                }
            }
        }
    }
}

private struct StorageMeasurementStateView: View {
    let state: StorageSizeState

    var body: some View {
        switch state.status {
        case .idle, .loaded:
            EmptyView()
        case .loading:
            Label("Dateizahlen und Größen werden im Hintergrund ermittelt.", systemImage: "hourglass")
                .font(.caption)
                .foregroundStyle(.secondary)
        case .partial, .failed, .stale:
            VStack(alignment: .leading, spacing: 3) {
                Label(title, systemImage: state.status == .failed ? "exclamationmark.triangle" : "clock.badge.exclamationmark")
                    .font(.caption.weight(.medium))
                    .foregroundStyle(.orange)
                if let message = state.message, !message.isEmpty {
                    Text(message)
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
                if let lastUpdated = state.lastUpdated {
                    Text("Letzter nutzbarer Stand: \(AppFormat.relative(lastUpdated.timeIntervalSince1970))")
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
            }
            .accessibilityElement(children: .combine)
        }
    }

    private var title: String {
        switch state.status {
        case .partial: "Nur ein Teil der Größen konnte gemessen werden."
        case .failed: "Dateizahlen und Größen konnten nicht gemessen werden."
        case .stale: "Die angezeigten Größen sind veraltet."
        default: ""
        }
    }
}
