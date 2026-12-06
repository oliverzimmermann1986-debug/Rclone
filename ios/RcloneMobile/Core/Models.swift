import Foundation
import CryptoKit

struct OverviewResponse: Decodable {
    let app: AppInfo
    let system: SystemSnapshot
    let services: ServicesSnapshot
    let pairs: PairSummary
    let jobs: JobOverview
    let alerts: [SystemAlert]
    let securityWarnings: [String]
    let generatedAt: Double

    enum CodingKeys: String, CodingKey {
        case app, system, services, pairs, jobs, alerts
        case securityWarnings = "security_warnings"
        case generatedAt = "generated_at"
    }

    init(
        app: AppInfo,
        system: SystemSnapshot,
        services: ServicesSnapshot,
        pairs: PairSummary,
        jobs: JobOverview,
        alerts: [SystemAlert],
        securityWarnings: [String] = [],
        generatedAt: Double
    ) {
        self.app = app
        self.system = system
        self.services = services
        self.pairs = pairs
        self.jobs = jobs
        self.alerts = alerts
        self.securityWarnings = securityWarnings
        self.generatedAt = generatedAt
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        app = try container.decode(AppInfo.self, forKey: .app)
        system = try container.decode(SystemSnapshot.self, forKey: .system)
        services = try container.decode(ServicesSnapshot.self, forKey: .services)
        pairs = try container.decode(PairSummary.self, forKey: .pairs)
        jobs = try container.decode(JobOverview.self, forKey: .jobs)
        alerts = try container.decodeIfPresent([SystemAlert].self, forKey: .alerts) ?? []
        securityWarnings = try container.decodeIfPresent([String].self, forKey: .securityWarnings) ?? []
        generatedAt = try container.decode(Double.self, forKey: .generatedAt)
    }
}

struct DeviceSession: Decodable, Identifiable, Equatable {
    let sid: String
    let device: String
    let ip: String
    let createdAt: Double
    let lastSeen: Double
    let current: Bool

    var id: String { sid }

    enum CodingKeys: String, CodingKey {
        case sid, device, ip, current
        case createdAt = "created_at"
        case lastSeen = "last_seen"
    }
}

struct DeviceSessionsResponse: Decodable {
    let sessions: [DeviceSession]
    let idleTimeoutSeconds: Int
    let sessionMaxAgeSeconds: Int

    enum CodingKeys: String, CodingKey {
        case sessions
        case idleTimeoutSeconds = "idle_timeout_seconds"
        case sessionMaxAgeSeconds = "session_max_age_seconds"
    }
}

struct SessionRevokeResponse: Decodable {
    let revoked: Bool
    let sid: String
}

struct SessionRevokeOthersResponse: Decodable {
    let revokedCount: Int

    enum CodingKeys: String, CodingKey {
        case revokedCount = "revoked_count"
    }
}

struct AppInfo: Decodable {
    let version: String
    let timezone: String
}

struct ServicesSnapshot: Decodable {
    let web: ServiceState
    let scheduler: SchedulerServiceState
}

struct ServiceState: Decodable {
    let enabled: String?
    let active: String?
}

struct SchedulerServiceState: Decodable {
    let enabled: String?
    let active: String?
    let configuredEnabled: Bool
    let control: SchedulerControl?

    enum CodingKeys: String, CodingKey {
        case enabled, active, control
        case configuredEnabled = "configured_enabled"
    }
}

struct SchedulerControl: Codable {
    let paused: Bool?
    let until: Double?
    let reason: String?
    let actor: String?
}

struct SchedulerPauseRequest: Encodable {
    let minutes: Int
    let reason = "Wartungsfenster per iPhone"
}

struct PairSummary: Decodable {
    let total: Int
    let enabled: Int
    let scheduled: Int
    let manual: Int
    let destructive: Int
    let health: [PairHealth]
}

struct PairHealth: Decodable, Identifiable {
    var id: String { historyKey }
    let name: String
    let historyKey: String
    let direction: String
    let mode: String
    let schedule: String
    let jobs: [PairJobAssignment]
    let nextRun: Double?
    let lastStatus: String?
    let lastRun: Double?
    let jobID: Int?
    let overdue: Bool?
    let error: String?
    var hasFailure: Bool {
        let status = lastStatus?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() ?? ""
        return ["error", "failed", "timeout", "stale"].contains(status)
            || (!["ok", "success", "successful", "passed", "cancelled"].contains(status) && !(error ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
    }

    enum CodingKeys: String, CodingKey {
        case name, direction, mode, schedule, jobs, overdue, error
        case historyKey = "history_key"
        case nextRun = "next_run"
        case lastStatus = "last_status"
        case lastRun = "last_run"
        case jobID = "job_id"
    }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        name = try values.decode(String.self, forKey: .name)
        historyKey = try values.decode(String.self, forKey: .historyKey)
        direction = try values.decode(String.self, forKey: .direction)
        mode = try values.decode(String.self, forKey: .mode)
        jobs = try values.decodeIfPresent([PairJobAssignment].self, forKey: .jobs) ?? []
        schedule = try values.decodeIfPresent(String.self, forKey: .schedule)
            ?? jobs.first?.schedule
            ?? "manual"
        nextRun = try values.decodeIfPresent(Double.self, forKey: .nextRun)
        lastStatus = try values.decodeIfPresent(String.self, forKey: .lastStatus)
        lastRun = try values.decodeIfPresent(Double.self, forKey: .lastRun)
        jobID = try values.decodeIfPresent(Int.self, forKey: .jobID)
        overdue = try values.decodeIfPresent(Bool.self, forKey: .overdue)
        error = try values.decodeIfPresent(String.self, forKey: .error)
    }
}

struct PairJobAssignment: Decodable, Identifiable {
    let id: String
    let name: String
    let schedule: String
}

struct JobOverview: Decodable {
    let last: JobRecord?
    let lastSuccess: JobRecord?
    let lastError: JobRecord?

    enum CodingKeys: String, CodingKey {
        case last
        case lastSuccess = "last_success"
        case lastError = "last_error"
    }
}

struct SystemAlert: Decodable, Identifiable {
    var id: String { level + message }
    let level: String
    let message: String
    var jobID: Int? = nil
    var kind: String? = nil
    var source: String? = nil

    enum CodingKeys: String, CodingKey {
        case level, message, kind, source
        case jobID = "job_id"
    }
}

struct SystemSnapshot: Decodable {
    let hostname: String
    let platform: String
    let kernel: String
    let python: String
    let virtualization: String
    let addresses: [String]
    let uptimeSeconds: Double
    let cpu: CPUMetrics
    let memory: MemoryMetrics
    let pids: PIDMetrics
    let dataDisk: DiskMetrics

    enum CodingKeys: String, CodingKey {
        case hostname, platform, kernel, python, virtualization, addresses, cpu, memory, pids
        case uptimeSeconds = "uptime_seconds"
        case dataDisk = "data_disk"
    }
}

struct CPUMetrics: Decodable {
    let count: Int
    let capacity: Double
    let source: String
    let load1: Double
    let load5: Double
    let load15: Double
    let loadPercent: Double?

    enum CodingKeys: String, CodingKey {
        case count, capacity, source
        case load1 = "load_1"
        case load5 = "load_5"
        case load15 = "load_15"
        case loadPercent = "load_percent"
    }
}

struct MemoryMetrics: Decodable {
    let totalBytes: Int64?
    let availableBytes: Int64?
    let usedBytes: Int64?
    let percentUsed: Double?
    let source: String?

    enum CodingKeys: String, CodingKey {
        case source
        case totalBytes = "total_bytes"
        case availableBytes = "available_bytes"
        case usedBytes = "used_bytes"
        case percentUsed = "percent_used"
    }
}

struct PIDMetrics: Decodable {
    let current: Int
    let max: Int?
    let percentUsed: Double?

    enum CodingKeys: String, CodingKey {
        case current, max
        case percentUsed = "percent_used"
    }
}

struct DiskMetrics: Decodable {
    let path: String
    let totalBytes: Int64?
    let usedBytes: Int64?
    let freeBytes: Int64?
    let percentUsed: Double?
    let error: String?

    enum CodingKeys: String, CodingKey {
        case path, error
        case totalBytes = "total_bytes"
        case usedBytes = "used_bytes"
        case freeBytes = "free_bytes"
        case percentUsed = "percent_used"
    }
}

struct StorageOverview: Decodable {
    let pairs: [StoragePair]
    let measurement: StorageMeasurementSummary?

    init(pairs: [StoragePair], measurement: StorageMeasurementSummary? = nil) {
        self.pairs = pairs
        self.measurement = measurement
    }
}

struct StorageMeasurementSummary: Decodable, Equatable {
    let state: String
    let total: Int
    let loaded: Int
    let failed: Int
    let stale: Int
    let measurementError: String?
    let measuredAt: Double?

    enum CodingKeys: String, CodingKey {
        case state, total, loaded, failed, stale
        case measurementError = "measurement_error"
        case measuredAt = "measured_at"
    }
}

struct StoragePair: Decodable, Identifiable {
    var id: String { name }
    let name: String
    let enabled: Bool
    let local: String
    let remote: String?
    let direction: String
    let source: String
    let target: String
    let localDisk: LocalDisk?
    let lastSync: Double?
    let lastTransferred: String?
    let sourceSize: PathSize?
    let targetSize: PathSize?
    let restoreEvidence: RestoreEvidence?

    enum CodingKeys: String, CodingKey {
        case name, enabled, local, remote, direction, source, target
        case localDisk = "local_disk"
        case lastSync = "last_sync"
        case lastTransferred = "last_transferred"
        case sourceSize = "source_size"
        case targetSize = "target_size"
        case remoteSize = "remote_size"
        case restoreEvidence = "restore_evidence"
    }
}

extension StoragePair {
    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        name = try values.decode(String.self, forKey: .name)
        enabled = try values.decodeIfPresent(Bool.self, forKey: .enabled) ?? true
        local = try values.decode(String.self, forKey: .local)
        remote = try values.decodeIfPresent(String.self, forKey: .remote)

        let decodedDirection = try values.decodeIfPresent(String.self, forKey: .direction)?
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
        direction = decodedDirection.flatMap { $0.isEmpty ? nil : $0 } ?? "bisync"

        let fallbackSource = direction == "pull" ? (remote ?? "") : local
        let fallbackTarget = direction == "pull" ? local : (remote ?? "")
        source = try values.decodeIfPresent(String.self, forKey: .source) ?? fallbackSource
        target = try values.decodeIfPresent(String.self, forKey: .target) ?? fallbackTarget
        localDisk = try values.decodeIfPresent(LocalDisk.self, forKey: .localDisk)
        lastSync = try values.decodeIfPresent(Double.self, forKey: .lastSync)
        restoreEvidence = try values.decodeIfPresent(RestoreEvidence.self, forKey: .restoreEvidence)

        let transferIsMissing = !values.contains(.lastTransferred)
        let transferIsNull: Bool
        if transferIsMissing {
            transferIsNull = false
        } else {
            transferIsNull = try values.decodeNil(forKey: .lastTransferred)
        }
        if transferIsMissing || transferIsNull {
            lastTransferred = nil
        } else if let text = try? values.decode(String.self, forKey: .lastTransferred) {
            lastTransferred = text
        } else if let bytes = try? values.decode(Int64.self, forKey: .lastTransferred) {
            // Alte Laufhistorien speicherten diesen Wert teilweise numerisch.
            // Der Wert wird nur als Hinweis angezeigt; wichtig ist, dass deshalb
            // nicht die komplette Storage-Antwort verworfen wird.
            lastTransferred = "\(bytes) B"
        } else if let bytes = try? values.decode(Double.self, forKey: .lastTransferred) {
            lastTransferred = "\(bytes) B"
        } else {
            lastTransferred = nil
        }

        let decodedSourceSize = try values.decodeIfPresent(PathSize.self, forKey: .sourceSize)
        let decodedTargetSize = try values.decodeIfPresent(PathSize.self, forKey: .targetSize)
        let legacyRemoteSize = try values.decodeIfPresent(PathSize.self, forKey: .remoteSize)
        if direction == "pull" {
            sourceSize = decodedSourceSize ?? legacyRemoteSize
            targetSize = decodedTargetSize
        } else {
            sourceSize = decodedSourceSize
            targetSize = decodedTargetSize ?? legacyRemoteSize
        }
    }
}

struct RestoreEvidence: Decodable, Equatable {
    var isCurrent: Bool {
        valid == true && state == "passed" && checksumVerified && (validUntil ?? 0) > Date().timeIntervalSince1970
    }
    var valid: Bool? = nil
    var validUntil: Double? = nil
    var binding: [String: String]? = nil
    var invalidReason: String? = nil
    var requestedSampleSize: Int? = nil
    var budgetBytes: Int64? = nil
    var sampleShortfallReason: String? = nil
    var warning: String? = nil
    let state: String
    let lastAttemptAt: Double?
    let lastSuccessAt: Double?
    let jobID: Int?
    let verifiedFiles: Int?
    let sampleSize: Int?
    let checksumVerified: Bool
    let error: String?

    var sampleScope: RestoreSampleScope {
        RestoreSampleScope(state: state, verifiedFiles: verifiedFiles, sampleSize: sampleSize,
            requestedSampleSize: requestedSampleSize, budgetBytes: budgetBytes,
            shortfallReason: sampleShortfallReason, warning: warning)
    }

    enum CodingKeys: String, CodingKey {
        case valid, binding, warning
        case requestedSampleSize = "requested_sample_size"
        case budgetBytes = "budget_bytes"
        case sampleShortfallReason = "sample_shortfall_reason"
        case validUntil = "valid_until"
        case invalidReason = "invalid_reason"
        case state, error
        case lastAttemptAt = "last_attempt_at"
        case lastSuccessAt = "last_success_at"
        case jobID = "job_id"
        case verifiedFiles = "verified_files"
        case sampleSize = "sample_size"
        case checksumVerified = "checksum_verified"
    }
}

/// Presentation of the latest attempt, never a substitute for a complete, current proof.
struct RestoreSampleScope {
    let state: String
    let verifiedFiles: Int?
    let sampleSize: Int?
    let requestedSampleSize: Int?
    let budgetBytes: Int64?
    let shortfallReason: String?
    let warning: String?

    var isPartial: Bool { state == "partial" }
    var countDescription: String {
        guard let verifiedFiles, let requested = requestedSampleSize ?? sampleSize else { return "Noch kein Beleg" }
        return "\(verifiedFiles) von \(requested) Dateien"
    }
    var budgetDescription: String? {
        guard let budgetBytes, budgetBytes > 0 else { return nil }
        if budgetBytes.isMultiple(of: 1_048_576) { return "\(budgetBytes / 1_048_576) MiB" }
        return "\(budgetBytes) Bytes"
    }
    var explanation: String {
        switch shortfallReason {
        case "byte_budget":
            return budgetDescription.map { "Das Datenlimit von \($0) begrenzt die Stichprobe." }
                ?? "Das Datenlimit begrenzt die Stichprobe."
        case "insufficient_eligible_files": return "Am Sicherungsziel waren nicht genügend geeignete Dateien verfügbar."
        case "listing_truncated": return "Die Dateiliste war begrenzt; weitere geeignete Dateien wurden nicht erfasst."
        default:
            let text = warning?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            return text.isEmpty ? "Die angeforderte Stichprobe wurde nicht vollständig geprüft." : text
        }
    }
    var message: String { "Prüfumfang begrenzt: \(countDescription) geprüft. \(explanation)" }
    var recommendation: String {
        let requested = requestedSampleSize.map { "\($0) Dateien" } ?? "der angeforderten Dateizahl"
        return "Lass die Stichprobe bei \(requested). Prüfe die Dateiauswahl und das Prüfprotokoll. Erhöhe das Datenlimit nur bewusst, wenn es den Prüfumfang begrenzt; danach erneut prüfen."
    }
}

struct LocalDisk: Decodable {
    let path: String?
    let exists: Bool?
    let totalBytes: Int64?
    let freeBytes: Int64?
    let percentUsed: Double?

    enum CodingKeys: String, CodingKey {
        case path, exists
        case totalBytes = "total_bytes"
        case freeBytes = "free_bytes"
        case percentUsed = "percent_used"
    }
}

struct PathSize: Decodable {
    let path: String?
    let count: Int?
    let bytes: Int64?
    let error: String?
    let measuredAt: Double?
    let measurementStatus: String?
    let measurementError: String?

    enum CodingKeys: String, CodingKey {
        case path, count, bytes, error
        case legacyRemote = "remote"
        case measuredAt = "measured_at"
        case measurementStatus = "measurement_status"
        case measurementError = "measurement_error"
    }
}

struct StorageCompositionBucket: Decodable, Identifiable, Equatable {
    let key: String
    let label: String
    let count: Int
    let bytes: Int64

    var id: String { key }
}

struct StorageCompositionResponse: Decodable, Equatable {
    let pair: String
    let side: String
    let path: String
    let count: Int?
    let bytes: Int64?
    let truncated: Bool?
    let categories: [StorageCompositionBucket]?
    let extensions: [StorageCompositionBucket]?
    let status: String
    let measuredAt: Double?
    let error: String?

    enum CodingKeys: String, CodingKey {
        case pair, side, path, count, bytes, truncated, categories, extensions, status, error
        case measuredAt = "measured_at"
    }
}

extension PathSize {
    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        path = try values.decodeIfPresent(String.self, forKey: .path)
            ?? values.decodeIfPresent(String.self, forKey: .legacyRemote)
        count = try values.decodeIfPresent(Int.self, forKey: .count)
        bytes = try values.decodeIfPresent(Int64.self, forKey: .bytes)
        error = try values.decodeIfPresent(String.self, forKey: .error)
        measuredAt = try values.decodeIfPresent(Double.self, forKey: .measuredAt)
        measurementStatus = try values.decodeIfPresent(String.self, forKey: .measurementStatus)
        measurementError = try values.decodeIfPresent(String.self, forKey: .measurementError)
    }
}

struct LogoutResult: Decodable, Equatable {
    let globalRevocation: Bool
    let localSessionCleared: Bool
    let detail: String?

    enum CodingKeys: String, CodingKey {
        case detail
        case globalRevocation = "global_revocation"
        case localSessionCleared = "local_session_cleared"
    }
}

private struct DynamicCodingKey: CodingKey {
    let stringValue: String
    let intValue: Int?

    init?(stringValue: String) {
        self.stringValue = stringValue
        intValue = nil
    }

    init?(intValue: Int) {
        stringValue = String(intValue)
        self.intValue = intValue
    }
}

enum JSONValue: Codable, Equatable {
    case string(String)
    case number(Double)
    case bool(Bool)
    case object([String: JSONValue])
    case array([JSONValue])
    case null

    init(from decoder: Decoder) throws {
        let value = try decoder.singleValueContainer()
        if value.decodeNil() { self = .null }
        else if let decoded = try? value.decode(Bool.self) { self = .bool(decoded) }
        else if let decoded = try? value.decode(Double.self) { self = .number(decoded) }
        else if let decoded = try? value.decode(String.self) { self = .string(decoded) }
        else if let decoded = try? value.decode([String: JSONValue].self) { self = .object(decoded) }
        else if let decoded = try? value.decode([JSONValue].self) { self = .array(decoded) }
        else { throw DecodingError.dataCorruptedError(in: value, debugDescription: "Unbekannter JSON-Wert") }
    }

    func encode(to encoder: Encoder) throws {
        var value = encoder.singleValueContainer()
        switch self {
        case let .string(decoded): try value.encode(decoded)
        case let .number(decoded): try value.encode(decoded)
        case let .bool(decoded): try value.encode(decoded)
        case let .object(decoded): try value.encode(decoded)
        case let .array(decoded): try value.encode(decoded)
        case .null: try value.encodeNil()
        }
    }
}

private func stableUUID5(_ identity: String) -> String {
    let namespace = UUID(uuidString: "6ba7b811-9dad-11d1-80b4-00c04fd430c8")!
    var namespaceValue = namespace.uuid
    let namespaceBytes = withUnsafeBytes(of: &namespaceValue) { Array($0) }
    let digest = Insecure.SHA1.hash(data: Data(namespaceBytes + Array(identity.utf8)))
    var bytes = Array(digest.prefix(16))
    bytes[6] = (bytes[6] & 0x0f) | 0x50
    bytes[8] = (bytes[8] & 0x3f) | 0x80
    return bytes.map { String(format: "%02x", $0) }.joined()
}

struct ConfigSnapshot: Codable {
    let revision: String
    let backup: BackupConfig
    private let extraSections: [String: JSONValue]

    init(revision: String, backup: BackupConfig, extraSections: [String: JSONValue] = [:]) {
        self.revision = revision
        self.backup = backup
        self.extraSections = extraSections
    }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: DynamicCodingKey.self)
        revision = try values.decode(String.self, forKey: DynamicCodingKey(stringValue: "_revision")!)
        backup = try values.decode(BackupConfig.self, forKey: DynamicCodingKey(stringValue: "backup")!)
        var extras: [String: JSONValue] = [:]
        for key in values.allKeys where !["_revision", "backup"].contains(key.stringValue) {
            extras[key.stringValue] = try values.decode(JSONValue.self, forKey: key)
        }
        extraSections = extras
    }

    func encode(to encoder: Encoder) throws {
        var values = encoder.container(keyedBy: DynamicCodingKey.self)
        for (name, value) in extraSections {
            try values.encode(value, forKey: DynamicCodingKey(stringValue: name)!)
        }
        try values.encode(revision, forKey: DynamicCodingKey(stringValue: "_revision")!)
        try values.encode(backup, forKey: DynamicCodingKey(stringValue: "backup")!)
    }

    func replacing(
        pairs: [PairConfig],
        jobs: [JobDefinition],
        revision replacementRevision: String? = nil
    ) -> ConfigSnapshot {
        ConfigSnapshot(
            revision: replacementRevision ?? revision,
            backup: backup.replacing(pairs: pairs, jobs: jobs),
            extraSections: extraSections
        )
    }

    var configuredUsername: String? {
        guard let web = extraSections["web"], case let .object(fields) = web,
              let raw = fields["username"], case let .string(username) = raw,
              !username.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
        return username
    }

    var pbsConfiguration: PBSConfiguration {
        guard let value = extraSections["pbs"],
              let data = try? JSONEncoder().encode(value),
              let decoded = try? JSONDecoder().decode(PBSConfiguration.self, from: data)
        else { return PBSConfiguration() }
        return decoded
    }

    func replacingPBSConfiguration(_ configuration: PBSConfiguration) -> ConfigSnapshot {
        var sections = extraSections
        if let data = try? JSONEncoder().encode(configuration),
           let value = try? JSONDecoder().decode(JSONValue.self, from: data) {
            sections["pbs"] = value
        }
        return ConfigSnapshot(revision: revision, backup: backup, extraSections: sections)
    }
}

struct PBSConfiguration: Codable, Equatable {
    var enabled: Bool
    var repository: String
    var namespace: String
    var backupID: String
    var fingerprint: String
    var password: String
    var timeoutHours: Double
    var keep: PBSKeepConfiguration
    var targets: [PBSTargetConfiguration]
    private var extras: [String: JSONValue]

    init(
        enabled: Bool = false,
        repository: String = "",
        namespace: String = "",
        backupID: String = "",
        fingerprint: String = "",
        password: String = "",
        timeoutHours: Double = 4,
        keep: PBSKeepConfiguration = PBSKeepConfiguration(),
        targets: [PBSTargetConfiguration] = [],
        extras: [String: JSONValue] = [:]
    ) {
        self.enabled = enabled
        self.repository = repository
        self.namespace = namespace
        self.backupID = backupID
        self.fingerprint = fingerprint
        self.password = password
        self.timeoutHours = timeoutHours
        self.keep = keep
        self.targets = targets
        self.extras = extras
    }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: DynamicCodingKey.self)
        func key(_ value: String) -> DynamicCodingKey { DynamicCodingKey(stringValue: value)! }
        enabled = try values.decodeIfPresent(Bool.self, forKey: key("enabled")) ?? false
        repository = try values.decodeIfPresent(String.self, forKey: key("repository")) ?? ""
        namespace = try values.decodeIfPresent(String.self, forKey: key("namespace")) ?? ""
        backupID = try values.decodeIfPresent(String.self, forKey: key("backup_id")) ?? ""
        fingerprint = try values.decodeIfPresent(String.self, forKey: key("fingerprint")) ?? ""
        password = try values.decodeIfPresent(String.self, forKey: key("password")) ?? ""
        timeoutHours = try values.decodeIfPresent(Double.self, forKey: key("timeout_hours")) ?? 4
        keep = try values.decodeIfPresent(PBSKeepConfiguration.self, forKey: key("keep")) ?? PBSKeepConfiguration()
        targets = try values.decodeIfPresent([PBSTargetConfiguration].self, forKey: key("targets")) ?? []
        let known = Set(["enabled", "repository", "namespace", "backup_id", "fingerprint", "password", "timeout_hours", "keep", "targets"])
        var preserved: [String: JSONValue] = [:]
        for codingKey in values.allKeys {
            if !known.contains(codingKey.stringValue) {
                preserved[codingKey.stringValue] = try values.decode(JSONValue.self, forKey: codingKey)
            }
        }
        extras = preserved
    }

    func encode(to encoder: Encoder) throws {
        var values = encoder.container(keyedBy: DynamicCodingKey.self)
        func key(_ value: String) -> DynamicCodingKey { DynamicCodingKey(stringValue: value)! }
        for (name, value) in extras { try values.encode(value, forKey: key(name)) }
        try values.encode(enabled, forKey: key("enabled"))
        try values.encode(repository, forKey: key("repository"))
        try values.encode(namespace, forKey: key("namespace"))
        try values.encode(backupID, forKey: key("backup_id"))
        try values.encode(fingerprint, forKey: key("fingerprint"))
        try values.encode(password, forKey: key("password"))
        try values.encode(timeoutHours, forKey: key("timeout_hours"))
        try values.encode(keep, forKey: key("keep"))
        try values.encode(targets, forKey: key("targets"))
    }
}

struct PBSKeepConfiguration: Codable, Equatable {
    var last: Int
    var daily: Int
    var weekly: Int
    var monthly: Int
    var yearly: Int

    init(last: Int = 3, daily: Int = 7, weekly: Int = 4, monthly: Int = 12, yearly: Int = 3) {
        self.last = last
        self.daily = daily
        self.weekly = weekly
        self.monthly = monthly
        self.yearly = yearly
    }

    enum CodingKeys: String, CodingKey {
        case last = "keep_last"
        case daily = "keep_daily"
        case weekly = "keep_weekly"
        case monthly = "keep_monthly"
        case yearly = "keep_yearly"
    }
}

struct PBSTargetConfiguration: Codable, Equatable, Identifiable {
    var id: String
    var name: String
    var paths: [String]
    var schedule: String
    var namespace: String
    var backupID: String
    var requireMountpoint: Bool
    var mountpoint: String
    var sentinelFile: String
    var minFiles: Int
    private var extras: [String: JSONValue]

    init(
        id: String = UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased(),
        name: String = "",
        paths: [String] = [],
        schedule: String = "manual",
        namespace: String = "",
        backupID: String = "",
        requireMountpoint: Bool = false,
        mountpoint: String = "",
        sentinelFile: String = "",
        minFiles: Int = 1,
        extras: [String: JSONValue] = [:]
    ) {
        self.id = id
        self.name = name
        self.paths = paths
        self.schedule = schedule
        self.namespace = namespace
        self.backupID = backupID
        self.requireMountpoint = requireMountpoint
        self.mountpoint = mountpoint
        self.sentinelFile = sentinelFile
        self.minFiles = minFiles
        self.extras = extras
    }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: DynamicCodingKey.self)
        func key(_ value: String) -> DynamicCodingKey { DynamicCodingKey(stringValue: value)! }
        id = try values.decodeIfPresent(String.self, forKey: key("id")) ?? UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
        name = try values.decodeIfPresent(String.self, forKey: key("name")) ?? ""
        paths = try values.decodeIfPresent([String].self, forKey: key("paths")) ?? []
        schedule = try values.decodeIfPresent(String.self, forKey: key("schedule")) ?? "manual"
        namespace = try values.decodeIfPresent(String.self, forKey: key("namespace")) ?? ""
        backupID = try values.decodeIfPresent(String.self, forKey: key("backup_id")) ?? ""
        requireMountpoint = try values.decodeIfPresent(Bool.self, forKey: key("require_mountpoint")) ?? false
        mountpoint = try values.decodeIfPresent(String.self, forKey: key("mountpoint")) ?? ""
        sentinelFile = try values.decodeIfPresent(String.self, forKey: key("sentinel_file")) ?? ""
        minFiles = try values.decodeIfPresent(Int.self, forKey: key("min_files")) ?? 1
        let known = Set(["id", "name", "paths", "schedule", "namespace", "backup_id", "require_mountpoint", "mountpoint", "sentinel_file", "min_files"])
        var preserved: [String: JSONValue] = [:]
        for codingKey in values.allKeys {
            if !known.contains(codingKey.stringValue) {
                preserved[codingKey.stringValue] = try values.decode(JSONValue.self, forKey: codingKey)
            }
        }
        extras = preserved
    }

    func encode(to encoder: Encoder) throws {
        var values = encoder.container(keyedBy: DynamicCodingKey.self)
        func key(_ value: String) -> DynamicCodingKey { DynamicCodingKey(stringValue: value)! }
        for (name, value) in extras { try values.encode(value, forKey: key(name)) }
        try values.encode(id, forKey: key("id"))
        try values.encode(name, forKey: key("name"))
        try values.encode(paths, forKey: key("paths"))
        try values.encode(schedule, forKey: key("schedule"))
        try values.encode(namespace, forKey: key("namespace"))
        try values.encode(backupID, forKey: key("backup_id"))
        try values.encode(requireMountpoint, forKey: key("require_mountpoint"))
        try values.encode(mountpoint, forKey: key("mountpoint"))
        try values.encode(sentinelFile, forKey: key("sentinel_file"))
        try values.encode(minFiles, forKey: key("min_files"))
    }
}

struct BackupConfig: Codable {
    let enabled: Bool?
    let timezone: String?
    let defaultSchedule: String?
    let pairs: [PairConfig]
    let jobs: [JobDefinition]
    private let extras: [String: JSONValue]

    init(
        enabled: Bool?,
        timezone: String?,
        defaultSchedule: String?,
        pairs: [PairConfig],
        jobs: [JobDefinition] = [],
        extras: [String: JSONValue] = [:]
    ) {
        self.enabled = enabled
        self.timezone = timezone
        self.defaultSchedule = defaultSchedule
        self.pairs = pairs
        self.jobs = jobs
        self.extras = extras
    }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: DynamicCodingKey.self)
        func key(_ value: String) -> DynamicCodingKey { DynamicCodingKey(stringValue: value)! }
        enabled = try values.decodeIfPresent(Bool.self, forKey: key("enabled"))
        timezone = try values.decodeIfPresent(String.self, forKey: key("timezone"))
        defaultSchedule = try values.decodeIfPresent(String.self, forKey: key("default_schedule"))
        pairs = try values.decodeIfPresent([PairConfig].self, forKey: key("pairs")) ?? []
        if values.contains(key("jobs")) {
            jobs = try values.decodeIfPresent([JobDefinition].self, forKey: key("jobs")) ?? []
        } else {
            let fallbackSchedule = defaultSchedule?.trimmingCharacters(in: .whitespacesAndNewlines)
            let retryMinutes = try values.decodeIfPresent(Int.self, forKey: key("scheduler_retry_minutes")) ?? 60
            jobs = pairs.map { pair in
                let pairSchedule = pair.legacySchedule?.trimmingCharacters(in: .whitespacesAndNewlines)
                let resolvedSchedule: String
                if let pairSchedule, !pairSchedule.isEmpty {
                    resolvedSchedule = pairSchedule
                } else if let fallbackSchedule, !fallbackSchedule.isEmpty {
                    resolvedSchedule = fallbackSchedule
                } else {
                    resolvedSchedule = "0 3 * * *"
                }
                return JobDefinition(
                    id: stableUUID5("rclone-job\0\(pair.name.trimmingCharacters(in: .whitespacesAndNewlines).lowercased())\0\(pair.id)"),
                    name: pair.name,
                    enabled: pair.enabled,
                    dataPathIDs: [pair.id],
                    schedule: resolvedSchedule,
                    executionMode: "sequential",
                    maxParallel: 1,
                    retryMinutes: min(max(retryMinutes, 1), 10_080)
                )
            }
        }
        let known = Set(["enabled", "timezone", "default_schedule", "pairs", "jobs"])
        var preserved: [String: JSONValue] = [:]
        for codingKey in values.allKeys where !known.contains(codingKey.stringValue) {
            preserved[codingKey.stringValue] = try values.decode(JSONValue.self, forKey: codingKey)
        }
        extras = preserved
    }

    func encode(to encoder: Encoder) throws {
        var values = encoder.container(keyedBy: DynamicCodingKey.self)
        func key(_ value: String) -> DynamicCodingKey { DynamicCodingKey(stringValue: value)! }
        for (name, value) in extras { try values.encode(value, forKey: key(name)) }
        try values.encodeIfPresent(enabled, forKey: key("enabled"))
        try values.encodeIfPresent(timezone, forKey: key("timezone"))
        try values.encodeIfPresent(defaultSchedule, forKey: key("default_schedule"))
        try values.encode(pairs, forKey: key("pairs"))
        try values.encode(jobs, forKey: key("jobs"))
    }

    func replacing(pairs: [PairConfig], jobs: [JobDefinition]) -> BackupConfig {
        BackupConfig(
            enabled: enabled,
            timezone: timezone,
            defaultSchedule: defaultSchedule,
            pairs: pairs,
            jobs: jobs,
            extras: extras
        )
    }
}

struct PairConfig: Codable, Identifiable {
    let stableID: String?
    var id: String {
        if let stableID, !stableID.isEmpty { return stableID }
        let normalizedDirection = direction.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let normalizedMode = normalizedDirection == "bisync"
            ? "bisync"
            : mode.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        return stableUUID5([
            "rclone",
            name.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
            remote.trimmingCharacters(in: .whitespacesAndNewlines),
            local.trimmingCharacters(in: .whitespacesAndNewlines),
            normalizedDirection,
            normalizedMode
        ].joined(separator: "\0"))
    }
    let name: String
    let local: String
    let remote: String
    let direction: String
    let mode: String
    let enabled: Bool
    let allowDelete: Bool
    let maxDelete: Int?
    let backupDir: String
    let minLocalFiles: Int
    let minRemoteFiles: Int
    let requireMountpoint: Bool
    let mountpoint: String
    let sentinelFile: String
    let recoverySnapshots: Bool
    let maxSuccessAgeHours: Double
    let exclude: String
    let failureDomain: String
    let airgapDevice: String
    let zfsSnapshot: Bool
    private let extras: [String: JSONValue]

    var legacySchedule: String? {
        guard case let .string(value)? = extras["schedule"] else { return nil }
        return value
    }

    init(
        stableID: String?, name: String, local: String, remote: String,
        direction: String = "push", mode: String = "copy", enabled: Bool = true,
        allowDelete: Bool = false, maxDelete: Int? = nil, backupDir: String = "",
        minLocalFiles: Int = 1, minRemoteFiles: Int = 0,
        requireMountpoint: Bool = false, mountpoint: String = "", sentinelFile: String = "",
        recoverySnapshots: Bool = false, maxSuccessAgeHours: Double = 0, exclude: String = "",
        failureDomain: String = "", airgapDevice: String = "", zfsSnapshot: Bool = false,
        extras: [String: JSONValue] = [:]
    ) {
        self.stableID = stableID
        self.name = name
        self.local = local
        self.remote = remote
        self.direction = direction
        self.mode = mode
        self.enabled = enabled
        self.allowDelete = allowDelete
        self.maxDelete = maxDelete
        self.backupDir = backupDir
        self.minLocalFiles = minLocalFiles
        self.minRemoteFiles = minRemoteFiles
        self.requireMountpoint = requireMountpoint
        self.mountpoint = mountpoint
        self.sentinelFile = sentinelFile
        self.recoverySnapshots = recoverySnapshots
        self.maxSuccessAgeHours = maxSuccessAgeHours
        self.exclude = exclude
        self.failureDomain = failureDomain
        self.airgapDevice = airgapDevice
        self.zfsSnapshot = direction == "push" ? zfsSnapshot : false
        var cleanedExtras = extras
        if direction != "push" {
            cleanedExtras.removeValue(forKey: "zfs_snapshot")
        }
        self.extras = cleanedExtras
    }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: DynamicCodingKey.self)
        func key(_ value: String) -> DynamicCodingKey { DynamicCodingKey(stringValue: value)! }
        stableID = try values.decodeIfPresent(String.self, forKey: key("id"))
        name = try values.decode(String.self, forKey: key("name"))
        local = try values.decode(String.self, forKey: key("local"))
        remote = try values.decode(String.self, forKey: key("remote"))
        direction = try values.decodeIfPresent(String.self, forKey: key("direction")) ?? "bisync"
        mode = try values.decodeIfPresent(String.self, forKey: key("mode")) ?? (direction == "bisync" ? "bisync" : "copy")
        enabled = try values.decodeIfPresent(Bool.self, forKey: key("enabled")) ?? true
        allowDelete = try values.decodeIfPresent(Bool.self, forKey: key("allow_delete")) ?? false
        maxDelete = try values.decodeIfPresent(Int.self, forKey: key("max_delete"))
        backupDir = try values.decodeIfPresent(String.self, forKey: key("backup_dir")) ?? ""
        minLocalFiles = try values.decodeIfPresent(Int.self, forKey: key("min_local_files")) ?? 1
        minRemoteFiles = try values.decodeIfPresent(Int.self, forKey: key("min_remote_files")) ?? 0
        requireMountpoint = try values.decodeIfPresent(Bool.self, forKey: key("require_mountpoint")) ?? false
        mountpoint = try values.decodeIfPresent(String.self, forKey: key("mountpoint")) ?? ""
        sentinelFile = try values.decodeIfPresent(String.self, forKey: key("sentinel_file")) ?? ""
        recoverySnapshots = try values.decodeIfPresent(Bool.self, forKey: key("recovery_snapshots")) ?? false
        maxSuccessAgeHours = try values.decodeIfPresent(Double.self, forKey: key("max_success_age_hours")) ?? 0
        failureDomain = try values.decodeIfPresent(String.self, forKey: key("failure_domain")) ?? ""
        airgapDevice = try values.decodeIfPresent(String.self, forKey: key("airgap_device")) ?? ""
        let decodedZfs = try values.decodeIfPresent(Bool.self, forKey: key("zfs_snapshot")) ?? false
        zfsSnapshot = direction == "push" ? decodedZfs : false
        if let textExclude = try? values.decodeIfPresent(String.self, forKey: key("exclude")) {
            exclude = textExclude
        } else if let listExclude = try? values.decodeIfPresent([String].self, forKey: key("exclude")) {
            exclude = listExclude.joined(separator: "\n")
        } else {
            exclude = ""
        }
        let known = Set([
            "id", "name", "local", "remote", "direction", "mode", "enabled",
            "allow_delete", "max_delete", "backup_dir", "min_local_files", "min_remote_files",
            "require_mountpoint", "mountpoint", "sentinel_file",
            "recovery_snapshots", "max_success_age_hours", "exclude",
            "failure_domain", "airgap_device", "zfs_snapshot"
        ])
        var preserved: [String: JSONValue] = [:]
        for codingKey in values.allKeys where !known.contains(codingKey.stringValue) {
            preserved[codingKey.stringValue] = try values.decode(JSONValue.self, forKey: codingKey)
        }
        extras = preserved
    }

    func encode(to encoder: Encoder) throws {
        var values = encoder.container(keyedBy: DynamicCodingKey.self)
        func key(_ value: String) -> DynamicCodingKey { DynamicCodingKey(stringValue: value)! }
        for (name, value) in extras { try values.encode(value, forKey: key(name)) }
        try values.encodeIfPresent(stableID, forKey: key("id"))
        try values.encode(name, forKey: key("name"))
        try values.encode(local, forKey: key("local"))
        try values.encode(remote, forKey: key("remote"))
        try values.encode(direction, forKey: key("direction"))
        try values.encode(mode, forKey: key("mode"))
        try values.encode(enabled, forKey: key("enabled"))
        try values.encode(allowDelete, forKey: key("allow_delete"))
        try values.encodeIfPresent(maxDelete, forKey: key("max_delete"))
        try values.encode(backupDir, forKey: key("backup_dir"))
        try values.encode(minLocalFiles, forKey: key("min_local_files"))
        try values.encode(minRemoteFiles, forKey: key("min_remote_files"))
        try values.encode(requireMountpoint, forKey: key("require_mountpoint"))
        try values.encode(mountpoint, forKey: key("mountpoint"))
        try values.encode(sentinelFile, forKey: key("sentinel_file"))
        try values.encode(recoverySnapshots, forKey: key("recovery_snapshots"))
        try values.encode(maxSuccessAgeHours, forKey: key("max_success_age_hours"))
        try values.encode(exclude, forKey: key("exclude"))
        if !failureDomain.isEmpty {
            try values.encode(failureDomain, forKey: key("failure_domain"))
        }
        if !airgapDevice.isEmpty {
            try values.encode(airgapDevice, forKey: key("airgap_device"))
        }
        if direction == "push" && zfsSnapshot {
            try values.encode(true, forKey: key("zfs_snapshot"))
        }
    }

    func replacing(
        name: String, local: String, remote: String, direction: String, mode: String,
        enabled: Bool, allowDelete: Bool, maxDelete: Int?, backupDir: String,
        minLocalFiles: Int, minRemoteFiles: Int, requireMountpoint: Bool,
        mountpoint: String, sentinelFile: String,
        recoverySnapshots: Bool? = nil, maxSuccessAgeHours: Double? = nil, exclude: String? = nil,
        failureDomain: String? = nil, airgapDevice: String? = nil, zfsSnapshot: Bool? = nil
    ) -> PairConfig {
        PairConfig(
            stableID: stableID,
            name: name,
            local: local,
            remote: remote,
            direction: direction,
            mode: mode,
            enabled: enabled,
            allowDelete: allowDelete,
            maxDelete: maxDelete,
            backupDir: backupDir,
            minLocalFiles: minLocalFiles,
            minRemoteFiles: minRemoteFiles,
            requireMountpoint: requireMountpoint,
            mountpoint: mountpoint,
            sentinelFile: sentinelFile,
            recoverySnapshots: recoverySnapshots ?? self.recoverySnapshots,
            maxSuccessAgeHours: maxSuccessAgeHours ?? self.maxSuccessAgeHours,
            exclude: exclude ?? self.exclude,
            failureDomain: failureDomain ?? self.failureDomain,
            airgapDevice: airgapDevice ?? self.airgapDevice,
            zfsSnapshot: direction == "push" ? (zfsSnapshot ?? self.zfsSnapshot) : false,
            extras: extras
        )
    }
}

struct JobDefinition: Codable, Identifiable {
    let id: String
    let name: String
    let enabled: Bool
    let dataPathIDs: [String]
    let schedule: String
    let executionMode: String
    let maxParallel: Int
    let retryMinutes: Int

    init(
        id: String = "", name: String = "", enabled: Bool = true,
        dataPathIDs: [String] = [], schedule: String = "manual",
        executionMode: String = "sequential", maxParallel: Int = 1,
        retryMinutes: Int = 60
    ) {
        self.id = id
        self.name = name
        self.enabled = enabled
        self.dataPathIDs = dataPathIDs
        self.schedule = schedule
        self.executionMode = executionMode
        self.maxParallel = executionMode == "sequential" ? 1 : max(1, maxParallel)
        self.retryMinutes = max(1, retryMinutes)
    }

    enum CodingKeys: String, CodingKey {
        case id, name, enabled, schedule
        case dataPathIDs = "data_path_ids"
        case executionMode = "execution_mode"
        case maxParallel = "max_parallel"
        case retryMinutes = "retry_minutes"
    }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        let decodedMode = try values.decodeIfPresent(String.self, forKey: .executionMode) ?? "sequential"
        self.init(
            id: try values.decodeIfPresent(String.self, forKey: .id) ?? "",
            name: try values.decodeIfPresent(String.self, forKey: .name) ?? "",
            enabled: try values.decodeIfPresent(Bool.self, forKey: .enabled) ?? true,
            dataPathIDs: try values.decodeIfPresent([String].self, forKey: .dataPathIDs) ?? [],
            schedule: try values.decodeIfPresent(String.self, forKey: .schedule) ?? "manual",
            executionMode: decodedMode,
            maxParallel: try values.decodeIfPresent(Int.self, forKey: .maxParallel) ?? 1,
            retryMinutes: try values.decodeIfPresent(Int.self, forKey: .retryMinutes) ?? 60
        )
    }
}

struct ConfigUpdateRequest: Encodable {
    let config: ConfigSnapshot
    let currentPassword: String?

    enum CodingKeys: String, CodingKey {
        case config
        case currentPassword = "current_password"
    }
}

struct ConfigSaveResponse: Decodable {
    let ok: Bool
    let warnings: [String]
    let config: ConfigSnapshot
}

struct JobPlan: Decodable {
    let ok: Bool
    let dryRun: Bool
    let totalPairs: Int
    let pairs: [JobPlanPair]
    let warnings: [String]
    let definitionID: String?
    let definitionName: String?

    enum CodingKeys: String, CodingKey {
        case ok, pairs, warnings
        case dryRun = "dry_run"
        case totalPairs = "total_pairs"
        case definitionID = "definition_id"
        case definitionName = "definition_name"
    }
}

struct JobPlanPair: Decodable, Identifiable {
    var id: String { name }
    let name: String
    let enabled: Bool?
    let direction: String?
    let mode: String?
    let command: String?
    let warnings: [String]?
    let error: String?
}

struct JobSearchResponse: Decodable {
    let items: [JobRecord]
    let total: Int
    let limit: Int
    let offset: Int
}

struct JobRecord: Decodable, Identifiable {
    var summary: [String: JSONValue]? = nil
    var displayStatus: String? = nil
    var dryRun: Bool? = nil
    var retryFailedPairs: [String]? = nil
    var isDryRun: Bool { dryRun == true || summary?["dry_run"] == .bool(true) }
    var effectiveStatus: String { displayStatus ?? status }
    let id: Int
    let kind: String
    let status: String
    let startedAt: Double
    let endedAt: Double?
    let logFile: String?
    let definitionID: String?
    let definitionName: String?
    let configRevision: String?

    enum CodingKeys: String, CodingKey {
        case id, kind, status, summary
        case displayStatus = "display_status"
        case dryRun = "dry_run"
        case retryFailedPairs = "retry_failed_pairs"
        case startedAt = "started_at"
        case endedAt = "ended_at"
        case logFile = "log_file"
        case definitionID = "definition_id"
        case definitionName = "definition_name"
        case configRevision = "config_revision"
    }
}

struct JobLogResponse: Decodable {
    let log: String
}

struct DoctorResponse: Decodable {
    let ok: Bool
    let level: String
    let checks: [DoctorCheck]
    let generatedAt: Double

    enum CodingKeys: String, CodingKey {
        case ok, level, checks
        case generatedAt = "generated_at"
    }
}

struct DoctorCheck: Decodable, Identifiable {
    var id: String { (name ?? title ?? "Prüfung") + (message ?? detail ?? "") }
    let name: String?
    let title: String?
    let level: String?
    let message: String?
    let detail: String?
}

struct ActionResponse: Decodable {
    let ok: Bool
    let jobID: Int?
    let error: String?
    let definitionIDs: [String]
    let definitionNames: [String]
    let startedDefinitions: [BatchDefinitionState]
    let queuedDefinitions: [BatchDefinitionState]
    let failedDefinitions: [BatchDefinitionState]
    let definitions: [BatchDefinitionState]
    let configRevision: String?
    let dryRun: Bool?

    enum CodingKeys: String, CodingKey {
        case ok, error
        case jobID = "job_id"
        case definitionIDs = "definition_ids"
        case definitionNames = "definition_names"
        case startedDefinitions = "started_definitions"
        case queuedDefinitions = "queued_definitions"
        case failedDefinitions = "failed_definitions"
        case definitions
        case configRevision = "config_revision"
        case dryRun = "dry_run"
    }

    init(
        ok: Bool,
        jobID: Int?,
        error: String?,
        definitionIDs: [String] = [],
        definitionNames: [String] = [],
        startedDefinitions: [BatchDefinitionState] = [],
        queuedDefinitions: [BatchDefinitionState] = [],
        failedDefinitions: [BatchDefinitionState] = [],
        definitions: [BatchDefinitionState] = [],
        configRevision: String? = nil,
        dryRun: Bool? = nil
    ) {
        self.ok = ok
        self.jobID = jobID
        self.error = error
        self.definitionIDs = definitionIDs
        self.definitionNames = definitionNames
        self.startedDefinitions = startedDefinitions
        self.queuedDefinitions = queuedDefinitions
        self.failedDefinitions = failedDefinitions
        self.definitions = definitions
        self.configRevision = configRevision
        self.dryRun = dryRun
    }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        ok = try values.decode(Bool.self, forKey: .ok)
        jobID = try values.decodeIfPresent(Int.self, forKey: .jobID)
        error = try values.decodeIfPresent(String.self, forKey: .error)
        definitionIDs = try values.decodeIfPresent([String].self, forKey: .definitionIDs) ?? []
        definitionNames = try values.decodeIfPresent([String].self, forKey: .definitionNames) ?? []
        startedDefinitions = try values.decodeIfPresent([BatchDefinitionState].self, forKey: .startedDefinitions) ?? []
        queuedDefinitions = try values.decodeIfPresent([BatchDefinitionState].self, forKey: .queuedDefinitions) ?? []
        failedDefinitions = try values.decodeIfPresent([BatchDefinitionState].self, forKey: .failedDefinitions) ?? []
        definitions = try values.decodeIfPresent([BatchDefinitionState].self, forKey: .definitions)
            ?? (startedDefinitions + queuedDefinitions + failedDefinitions)
        configRevision = try values.decodeIfPresent(String.self, forKey: .configRevision)
        dryRun = try values.decodeIfPresent(Bool.self, forKey: .dryRun)
    }
}

struct BatchDefinitionState: Decodable, Identifiable, Equatable {
    var id: String { definitionID }
    let definitionID: String
    let definitionName: String
    let state: String
    let jobID: Int?

    enum CodingKeys: String, CodingKey {
        case state
        case definitionID = "definition_id"
        case definitionName = "definition_name"
        case jobID = "job_id"
    }
}

struct PushDeviceRegistration: Encodable {
    let token: String
    let environment: String
    let appVersion: String

    enum CodingKeys: String, CodingKey {
        case token, environment
        case appVersion = "app_version"
    }
}

struct PushDeviceRemoval: Encodable {
    let token: String
}

struct PushRegistrationResponse: Decodable {
    let ok: Bool
    let serverID: String?

    init(ok: Bool, serverID: String? = nil) {
        self.ok = ok
        self.serverID = serverID
    }

    enum CodingKeys: String, CodingKey {
        case ok
        case serverID = "server_id"
    }
}

struct PushServerBinding: Equatable {
    let serverID: String
    let origin: String
    let session: Int

    init?(serverID: String?, origin: String, session: Int) {
        guard let serverID = Self.validatedServerID(serverID), !origin.isEmpty else { return nil }
        self.serverID = serverID
        self.origin = origin
        self.session = session
    }

    static func validatedServerID(_ value: String?) -> String? {
        guard let value, value.utf8.count == 64,
              value.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) else { return nil }
        return value
    }

    func matches(serverID: String?, origin: String, session: Int) -> Bool {
        Self.validatedServerID(serverID) == self.serverID && self.origin == origin && self.session == session
    }
}

struct PushStatus: Decodable {
    let configured: Bool
    let registeredDevices: Int
    let events: [String]
    let deviceLeaseDays: Int
    let outbox: PushOutboxStatus

    enum CodingKeys: String, CodingKey {
        case configured, events, outbox
        case registeredDevices = "registered_devices"
        case deviceLeaseDays = "device_lease_days"
    }
}

struct PushOutboxStatus: Decodable {
    let pending: Int
    let sent: Int
    let failed: Int
    let lastError: String?
    let lastErrorAt: Double?

    enum CodingKeys: String, CodingKey {
        case pending, sent, failed
        case lastError = "last_error"
        case lastErrorAt = "last_error_at"
    }
}

struct QuickSyncRequest: Encodable {
    let remote: String
    let local: String
    let direction: String
    let mode: String
    let dryRun: Bool
    let allowDelete: Bool
    let maxDelete: Int?
    let minLocalFiles: Int

    enum CodingKeys: String, CodingKey {
        case remote, local, direction, mode
        case dryRun = "dry_run"
        case allowDelete = "allow_delete"
        case maxDelete = "max_delete"
        case minLocalFiles = "min_local_files"
    }
}

struct BrowseResponse: Decodable {
    let path: String
    let parent: String?
    let isRoot: Bool?
    let entries: [BrowseEntry]
    let truncated: Bool?
    let searchQuery: String?
    let error: String?

    enum CodingKeys: String, CodingKey {
        case path, parent, entries, truncated, error
        case isRoot = "is_root"
        case searchQuery = "search_query"
    }
}

struct BrowseEntry: Decodable, Identifiable {
    var id: String { path }
    let name: String
    let path: String
    let isDir: Bool
    let isRoot: Bool?

    enum CodingKeys: String, CodingKey {
        case name, path
        case isDir = "is_dir"
        case isRoot = "is_root"
    }
}

struct CreateDirectoryRequest: Encodable {
    let kind: String
    let parent: String
    let name: String
}

struct CreateDirectoryResponse: Decodable {
    let ok: Bool
    let kind: String
    let path: String
}

struct AuditResponse: Decodable {
    let ok: Bool
    let events: [AuditEvent]
}

struct AuditEvent: Decodable, Identifiable {
    let id: Int
    let eventType: String
    let actor: String
    let createdAt: Double
    let details: [String: JSONValue]

    enum CodingKeys: String, CodingKey {
        case id, actor, details
        case eventType = "event_type"
        case createdAt = "created_at"
    }
}

struct MaintenanceLogsResponse: Decodable {
    let root: String
    let logs: [MaintenanceLog]
}

struct MaintenanceLog: Decodable, Identifiable {
    var id: String { path }
    let path: String
    let size: Int64
    let mtime: Double
}

struct DatabaseStatus: Decodable {
    let ok: Bool
    let stats: DatabaseStats
    let integrity: DatabaseIntegrity
}

struct DatabaseStats: Decodable {
    let jobs: Int
    let pairRuns: Int
    let authFailures: Int
    let running: Int
    let auditEvents: Int
    let runtimeSettings: Int
    let bytes: Int64

    enum CodingKeys: String, CodingKey {
        case jobs, running, bytes
        case pairRuns = "pair_runs"
        case authFailures = "auth_failures"
        case auditEvents = "audit_events"
        case runtimeSettings = "runtime_settings"
    }
}

struct DatabaseIntegrity: Decodable {
    let ok: Bool
    let quickCheck: String
    let foreignKeyErrors: Int

    enum CodingKeys: String, CodingKey {
        case ok
        case quickCheck = "quick_check"
        case foreignKeyErrors = "foreign_key_errors"
    }
}

struct DatabasePruneResponse: Decodable {
    let ok: Bool
    let deletedJobs: Int
    let deletedAuthRows: Int
    let deletedAuditEvents: Int
    let stats: DatabaseStats

    enum CodingKeys: String, CodingKey {
        case ok, stats
        case deletedJobs = "deleted_jobs"
        case deletedAuthRows = "deleted_auth_rows"
        case deletedAuditEvents = "deleted_audit_events"
    }
}

struct SnapshotListResponse: Decodable {
    let ok: Bool
    let snapshots: [ConfigSnapshotEntry]
    let maxSnapshots: Int

    enum CodingKeys: String, CodingKey {
        case ok, snapshots
        case maxSnapshots = "max_snapshots"
    }
}

struct ConfigSnapshotEntry: Decodable, Identifiable {
    var id: String { name }
    let name: String
    let size: Int64
    let mtime: Double
    let sha256: String
}

struct SnapshotCreateResponse: Decodable {
    let ok: Bool
    let snapshot: ConfigSnapshotEntry
}

struct SnapshotRestoreRequest: Encodable {
    let name: String
    let currentPassword: String
    let expectedRevision: String
    let sha256: String

    enum CodingKeys: String, CodingKey {
        case name, sha256
        case currentPassword = "current_password"
        case expectedRevision = "expected_revision"
    }
}

struct SnapshotRestoreResponse: Decodable {
    let ok: Bool
    let warnings: [String]
    let revision: String
    let reauthenticate: Bool
}

struct FilterFile: Decodable {
    let path: String
    let exists: Bool
    let content: String
    let revision: String
}

struct FilterFileSaveRequest: Encodable {
    let content: String
    let revision: String
    let currentPassword: String

    enum CodingKeys: String, CodingKey {
        case content, revision
        case currentPassword = "current_password"
    }
}

struct FilterFileSaveResponse: Decodable {
    let ok: Bool
    let path: String
    let bytes: Int
    let revision: String
}

struct PasswordChangeRequest: Encodable {
    let currentPassword: String
    let newPassword: String

    enum CodingKeys: String, CodingKey {
        case currentPassword = "current_password"
        case newPassword = "new_password"
    }
}

struct PasswordChangeResponse: Decodable {
    let ok: Bool
    let message: String
    let reauthenticate: Bool
}

struct BackupProgress: Decodable {
    let running: Bool
    let jobID: Int?
    let startedAt: Double?
    let elapsedSeconds: Int?
    let pairs: [BackupPairProgress]?
    let totalPairs: Int?
    let donePairs: Int?
    let last: JobRecord?

    enum CodingKeys: String, CodingKey {
        case running, pairs, last
        case jobID = "job_id"
        case startedAt = "started_at"
        case elapsedSeconds = "elapsed_sec"
        case totalPairs = "total_pairs"
        case donePairs = "done_pairs"
    }
}

struct BackupPairProgress: Decodable, Identifiable {
    var id: String { name }
    let name: String
    let status: String
    let transferred: String?
    let total: String?
    let percent: Double?
    let speed: String?
    let eta: String?
    let error: String?
    let lastProgressAt: Double?
    let stallTimeoutSeconds: Int?
    let maxRuntimeSeconds: Int?

    enum CodingKeys: String, CodingKey {
        case name, status, transferred, total, percent, speed, eta, error
        case lastProgressAt = "last_progress_at"
        case stallTimeoutSeconds = "stall_timeout_sec"
        case maxRuntimeSeconds = "max_runtime_sec"
    }
}

struct PBSStatus: Decodable {
    let enabled: Bool
    let clientAvailable: Bool
    let repository: String
    let namespace: String
    let running: Bool
    let runningJob: JobRecord?
    let targets: [PBSTarget]

    enum CodingKeys: String, CodingKey {
        case enabled, repository, namespace, running, targets
        case clientAvailable = "client_available"
        case runningJob = "running_job"
    }
}

struct PBSTarget: Decodable, Identifiable {
    var id: String { name }
    let name: String
    let paths: [String]
    let schedule: String
    let namespace: String
    let lastSuccess: Double?
    let nextRun: Double?

    enum CodingKeys: String, CodingKey {
        case name, paths, schedule, namespace
        case lastSuccess = "last_success"
        case nextRun = "next_run"
    }
}

struct PBSRunRequest: Encodable {
    let target: String?
}

// MARK: - Recovery Center

struct RecoveryPassResponse: Codable {
    let schema: String
    let generatedAt: Double
    let appVersion: String
    let hostname: String
    let protection: RecoveryProtectionScore
    let dataPaths: [RecoveryDataPath]
    let quarantine: RecoveryQuarantineResponse
    let pathsIncluded: Bool

    enum CodingKeys: String, CodingKey {
        case schema, hostname, protection, quarantine
        case generatedAt = "generated_at"
        case appVersion = "app_version"
        case dataPaths = "data_paths"
        case pathsIncluded = "paths_included"
    }
}

struct RecoveryProtectionScore: Codable {
    let score: Int
    let state: String
    let components: [RecoveryScoreComponent]
}

struct RecoveryScoreComponent: Codable, Identifiable {
    var id: String { key }
    let key: String
    let points: Int
    let maximum: Int

    enum CodingKeys: String, CodingKey {
        case key = "id"
        case points, maximum
    }
}

struct RecoveryDataPath: Codable, Identifiable {
    var id: String { name }
    let name: String
    let direction: String
    let enabled: Bool
    let source: String
    let target: String
    let lastSyncAt: Double?
    let rpoSeconds: Int?
    let restore: RecoveryRestoreProof

    enum CodingKeys: String, CodingKey {
        case name, direction, enabled, source, target, restore
        case lastSyncAt = "last_sync_at"
        case rpoSeconds = "rpo_seconds"
    }
}

struct RecoveryRestoreProof: Codable {
    var isCurrent: Bool {
        valid == true && state == "passed" && checksumVerified && (validUntil ?? 0) > Date().timeIntervalSince1970
    }
    var valid: Bool? = nil
    var validUntil: Double? = nil
    var binding: [String: String]? = nil
    var invalidReason: String? = nil
    var requestedSampleSize: Int? = nil
    var budgetBytes: Int64? = nil
    var sampleShortfallReason: String? = nil
    var warning: String? = nil
    let state: String
    let lastAttemptAt: Double?
    let lastSuccessAt: Double?
    let jobID: Int?
    let verifiedFiles: Int?
    let sampleSize: Int?
    let checksumVerified: Bool
    let error: String?
    let durationSeconds: Double?

    var sampleScope: RestoreSampleScope {
        RestoreSampleScope(state: state, verifiedFiles: verifiedFiles, sampleSize: sampleSize,
            requestedSampleSize: requestedSampleSize, budgetBytes: budgetBytes,
            shortfallReason: sampleShortfallReason, warning: warning)
    }

    enum CodingKeys: String, CodingKey {
        case valid, binding, warning
        case requestedSampleSize = "requested_sample_size"
        case budgetBytes = "budget_bytes"
        case sampleShortfallReason = "sample_shortfall_reason"
        case validUntil = "valid_until"
        case invalidReason = "invalid_reason"
        case state, error
        case lastAttemptAt = "last_attempt_at"
        case lastSuccessAt = "last_success_at"
        case jobID = "job_id"
        case verifiedFiles = "verified_files"
        case sampleSize = "sample_size"
        case checksumVerified = "checksum_verified"
        case durationSeconds = "duration_sec"
    }
}

struct RecoveryQuarantineResponse: Codable {
    let active: Int
    let items: [RecoveryQuarantineItem]
}

struct RecoveryQuarantineItem: Codable, Identifiable {
    var id: String { historyKey + String(detectedAt) }
    let pair: String
    let historyKey: String
    let detectedAt: Double
    let previousCount: Int?
    let currentCount: Int?
    let previousBytes: Int64?
    let currentBytes: Int64?
    let fileDropPercent: Double?
    let sizeDropPercent: Double?

    enum CodingKeys: String, CodingKey {
        case pair
        case historyKey = "history_key"
        case detectedAt = "detected_at"
        case previousCount = "previous_count"
        case currentCount = "current_count"
        case previousBytes = "previous_bytes"
        case currentBytes = "current_bytes"
        case fileDropPercent = "file_drop_percent"
        case sizeDropPercent = "size_drop_percent"
    }
}

struct RecoveryCalendarResponse: Decodable {
    let days: [RecoveryCalendarDay]
    let timezone: String
}

struct RecoveryCalendarDay: Decodable, Identifiable {
    var id: String { date }
    let date: String
    let total: Int
    let successful: Int
    let failed: Int
    let cancelled: Int
    let restoreTests: Int
    let state: String

    enum CodingKeys: String, CodingKey {
        case date, total, successful, failed, cancelled, state
        case restoreTests = "restore_tests"
    }
}

struct RecoveryPoliciesResponse: Decodable {
    let profiles: [RecoveryPolicyProfile]
}

struct RecoveryPolicyProfile: Decodable, Identifiable {
    let id: String
    let name: String
    let description: String
    let pair: [String: JSONValue]
    let job: [String: JSONValue]
    let restore: [String: JSONValue]
}

struct RecoveryBrowseResponse: Decodable {
    let pair: String
    let path: String
    let items: [RecoveryBrowseItem]
}

struct RecoveryBrowseItem: Decodable, Identifiable {
    var id: String { path }
    let name: String
    let path: String
    let isDirectory: Bool
    let size: Int64?
    let modifiedAt: JSONValue?

    enum CodingKeys: String, CodingKey {
        case name, path, size
        case isDirectory = "is_dir"
        case modifiedAt = "modified_at"
    }
}

struct SelectiveRestoreRequest: Encodable {
    let identity: String
    let paths: [String]
    let maxTotalMB: Int
    let pointID: String

    init(identity: String, paths: [String], maxTotalMB: Int, pointID: String = "current") {
        self.identity = identity
        self.paths = paths
        self.maxTotalMB = maxTotalMB
        self.pointID = pointID
    }

    enum CodingKeys: String, CodingKey {
        case identity, paths
        case maxTotalMB = "max_total_mb"
        case pointID = "point_id"
    }
}

struct SelectiveRestoreResponse: Decodable {
    let ok: Bool
    let jobID: Int
    let status: String

    enum CodingKeys: String, CodingKey {
        case ok, status
        case jobID = "job_id"
    }
}

struct RecoveryReauthenticationRequest: Encodable {
    let currentPassword: String

    enum CodingKeys: String, CodingKey {
        case currentPassword = "current_password"
    }
}

struct RecoveryHandoverRequest: Encodable {
    let currentPassword: String
    let passphrase: String
    let includePaths: Bool

    enum CodingKeys: String, CodingKey {
        case passphrase
        case currentPassword = "current_password"
        case includePaths = "include_paths"
    }
}

struct RecoveryPointsResponse: Decodable {
    let pair: String
    let points: [RecoveryPoint]
}

struct RecoveryPoint: Decodable, Identifiable, Hashable {
    let id: String
    let label: String
    let createdAt: Double?
    let kind: String
    var complete: Bool? = nil
    var files: Int? = nil
    var totalBytes: Int64? = nil
    var storage: String? = nil
    var warning: String? = nil

    enum CodingKeys: String, CodingKey {
        case id, label, kind, complete, files, storage, warning
        case totalBytes = "total_bytes"
        case createdAt = "created_at"
    }
}

struct RecoveryPointBrowseResponse: Decodable {
    let pair: String
    let pointID: String
    let path: String
    let items: [RecoveryBrowseItem]

    enum CodingKeys: String, CodingKey {
        case pair, path, items
        case pointID = "point_id"
    }
}

struct RecoveryDiffResponse: Decodable {
    var warning: String? = nil
    var verification: String? = nil
    let pair: String
    let fromPoint: String
    let toPoint: String
    let added: [RecoveryDiffItem]
    let removed: [RecoveryDiffItem]
    let changed: [RecoveryChangedItem]
    let counts: RecoveryDiffCounts
    let truncated: Bool

    enum CodingKeys: String, CodingKey {
        case warning, verification
        case pair, added, removed, changed, counts, truncated
        case fromPoint = "from_point"
        case toPoint = "to_point"
    }
}

struct RecoveryDiffCounts: Decodable {
    let added: Int
    let removed: Int
    let changed: Int
}

struct RecoveryDiffItem: Decodable, Identifiable {
    var id: String { path }
    let path: String
    let size: Int64
}

struct RecoveryChangedItem: Decodable, Identifiable {
    var id: String { path }
    let path: String
    let fromSize: Int64
    let toSize: Int64

    enum CodingKeys: String, CodingKey {
        case path
        case fromSize = "from_size"
        case toSize = "to_size"
    }
}

struct VaultUploadRequest: Encodable {
    let identity: String
    let filename: String
    let size: Int64
    let sha256: String
    let sourceType: String
    let deviceName: String
    var localOnly: Bool = false

    enum CodingKeys: String, CodingKey {
        case localOnly = "local_only"
        case identity, filename, size, sha256
        case sourceType = "source_type"
        case deviceName = "device_name"
    }
}

struct VaultUploadStatus: Decodable, Identifiable {
    let id: String
    let pair: String
    let identity: String
    let filename: String
    let sourceType: String
    let deviceName: String
    let size: Int64
    let sha256: String
    let received: Int64
    let status: String
    let deduplicated: Bool
    let verified: Bool
    let targetRelative: String
    var targetRoot: String? = nil
    var cloud: Bool? = nil
    var localOnly: Bool? = nil
    let createdAt: Double
    let updatedAt: Double
    let completedAt: Double?
    let error: String?

    var fractionCompleted: Double {
        guard size > 0 else { return 0 }
        return min(1, max(0, Double(received) / Double(size)))
    }

    enum CodingKeys: String, CodingKey {
        case id, pair, identity, filename, size, sha256, received, status, deduplicated, verified, error
        case sourceType = "source_type"
        case deviceName = "device_name"
        case targetRelative = "target_relative"
        case targetRoot = "target_root"
        case cloud
        case localOnly = "local_only"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
        case completedAt = "completed_at"
    }
}

struct VaultLibraryResponse: Decodable {
    let items: [VaultUploadStatus]
}
