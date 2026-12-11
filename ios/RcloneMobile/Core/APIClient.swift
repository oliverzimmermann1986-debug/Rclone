import Foundation
import Darwin

struct APIServerOrigin: Equatable, Sendable {
    let scheme: String
    let host: String
    let port: Int

    init?(_ url: URL) {
        guard let components = URLComponents(url: url, resolvingAgainstBaseURL: false),
              let scheme = components.scheme?.lowercased(),
              ["http", "https"].contains(scheme),
              let host = components.host?.lowercased(), !host.isEmpty,
              host.rangeOfCharacter(from: .whitespacesAndNewlines.union(.controlCharacters)) == nil,
              !host.contains("/"), !host.contains("\\"),
              components.user == nil, components.password == nil else { return nil }
        let port = components.port ?? (scheme == "https" ? 443 : 80)
        guard (1...65535).contains(port) else { return nil }
        self.scheme = scheme
        self.host = host
        self.port = port
    }
}

/// The same delegate also runs per task, so injected URLSessions cannot bypass it.
final class APIOriginPolicy: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    private let origin: APIServerOrigin?

    init(baseURL: URL) {
        origin = APIServerOrigin(baseURL)
        super.init()
    }

    func allows(_ url: URL?) -> Bool {
        guard let origin, let url, let candidate = APIServerOrigin(url) else { return false }
        return candidate == origin
    }

    func validateRequest(_ request: URLRequest) throws {
        guard allows(request.url) else { throw APIError.invalidServer }
    }

    func validateResponse(_ response: URLResponse) throws {
        guard allows(response.url) else { throw APIError.invalidResponse }
    }

    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        // Reject before URLSession can replay a password body or attach cookies
        // to another host, port or scheme. Proxy path changes remain supported.
        completionHandler(allows(response.url) && allows(request.url) ? request : nil)
    }
}

enum APIError: LocalizedError, Equatable {
    case invalidServer
    case unauthenticated
    case invalidResponse
    case incompatibleResponse(resource: String)
    case serverFeatureUnavailable(feature: String)
    case server(status: Int, message: String)
    case loginFailed
    case loginRateLimited(retryAfterSeconds: Int)
    case loginSecurityFailed
    case missingCSRF
    case configConflict(message: String, currentRevision: String?)
    case configRevisionRequired(message: String, currentRevision: String?)
    case configReauthenticationRequired(message: String)
    case configValidation(errors: [String])
    case revisionConflict(message: String, currentRevision: String?)
    case reauthenticationRequired(message: String)

    var errorDescription: String? {
        switch self {
        case .invalidServer:
            "Bitte eine gültige HTTP- oder HTTPS-Adresse eingeben."
        case .unauthenticated:
            "Die Sitzung ist abgelaufen. Bitte erneut anmelden."
        case .invalidResponse:
            "Die Serverantwort konnte nicht geprüft werden. Prüfe, ob die Adresse zu deinem Sicherpfad-Server gehört, und versuche es erneut."
        case let .incompatibleResponse(resource):
            "\(resource) konnte nicht gelesen werden. Aktualisiere Server oder App und versuche es erneut."
        case let .serverFeatureUnavailable(feature):
            "Diese Serverversion unterstützt „\(feature)“ noch nicht. Aktualisiere den Sicherpfad-Server und versuche es erneut."
        case let .server(_, message):
            message
        case .loginFailed:
            "Benutzername oder Passwort ist falsch."
        case let .loginRateLimited(seconds):
            "Zu viele Anmeldeversuche. Bitte in \(seconds) Sekunden erneut versuchen."
        case .loginSecurityFailed:
            "Die Sicherheitsprüfung der Anmeldung ist fehlgeschlagen. Prüfe die Serveradresse und versuche es erneut."
        case .missingCSRF:
            "Die Sicherheitssitzung fehlt. Bitte erneut anmelden."
        case let .configConflict(message, _), let .configRevisionRequired(message, _):
            message
        case let .configReauthenticationRequired(message):
            message
        case let .configValidation(errors):
            errors.isEmpty ? "Die Konfiguration ist ungültig." : errors.joined(separator: "\n")
        case let .revisionConflict(message, _), let .reauthenticationRequired(message):
            message
        }
    }
}

protocol APIClientProtocol: AnyObject {
    func getRecoveryStaging() async throws -> RecoveryStagingResponse
    func downloadRecoveryStagingArchive(recoveryID: String) async throws -> URL
    func removeRecoveryStaging(id: String, currentPassword: String) async throws -> ActionResponse
    func removeVaultLocalCopy(uploadID: String, currentPassword: String) async throws -> ActionResponse
    func getRemoteProviders() async throws -> RemoteProvidersResponse
    func startRemoteSetup(_ request: RemoteSetupStart) async throws -> RemoteSetupSession
    func startRemoteSetup(name: String, provider: String) async throws -> RemoteSetupSession
    func answerRemoteSetup(id: String, answer: String, step: Int) async throws -> RemoteSetupSession
    func saveRemoteSetup(id: String) async throws -> RemoteSetupSaved
    func cancelRemoteSetup(id: String) async throws
    func login(username: String, password: String) async throws
    func exchangeWebAuthnToken(_ token: String, verifier: String) async throws
    func getWebAuthnCredentials() async throws -> WebAuthnCredentialsResponse
    func createNativeWebAuthnRegistration(
        method: String,
        label: String,
        appChallenge: String,
        currentPassword: String
    ) async throws -> NativeWebAuthnRegistrationTicket
    func getOverview() async throws -> OverviewResponse
    func getStorage(includeSizes: Bool, forceRefresh: Bool) async throws -> StorageOverview
    func getStorageComposition(pair: String, side: String, forceRefresh: Bool) async throws -> StorageCompositionResponse
    func getConfig() async throws -> ConfigSnapshot
    func getJobDefinitions() async throws -> [JobDefinition]
    func updateConfig(_ config: ConfigSnapshot, currentPassword: String?) async throws -> ConfigSaveResponse
    func getJobDefinitionPlan(id: String, dryRun: Bool) async throws -> JobPlan
    func runJobDefinition(id: String, dryRun: Bool) async throws -> ActionResponse
    func runAllJobDefinitions(dryRun: Bool) async throws -> ActionResponse
    func runQuickSync(_ request: QuickSyncRequest) async throws -> ActionResponse
    func checkPair(name: String) async throws -> ActionResponse
    func runRestoreTest(pair: String?) async throws -> ActionResponse
    func browseLocal(path: String) async throws -> BrowseResponse
    func browseRemote(path: String) async throws -> BrowseResponse
    func searchBrowse(path: String, query: String, isRemote: Bool) async throws -> BrowseResponse
    func createDirectory(kind: String, parent: String, name: String) async throws -> CreateDirectoryResponse
    func getAuditEvents(limit: Int) async throws -> AuditResponse
    func getMaintenanceLogs(limit: Int) async throws -> MaintenanceLogsResponse
    func getDatabaseStatus() async throws -> DatabaseStatus
    func pruneDatabase(days: Int, keepLatest: Int) async throws -> DatabasePruneResponse
    func getConfigSnapshots() async throws -> SnapshotListResponse
    func createConfigSnapshot() async throws -> SnapshotCreateResponse
    func restoreConfigSnapshot(_ request: SnapshotRestoreRequest) async throws -> SnapshotRestoreResponse
    func getFilterFile() async throws -> FilterFile
    func saveFilterFile(_ request: FilterFileSaveRequest) async throws -> FilterFileSaveResponse
    func changePassword(current: String, new: String) async throws -> PasswordChangeResponse
    func downloadSupportBundle() async throws -> URL
    func getJobs(limit: Int) async throws -> JobSearchResponse
    func searchJobs(kind: String?, status: String?, query: String, limit: Int, offset: Int) async throws -> JobSearchResponse
    func downloadJobsCSV(kind: String?, status: String?, query: String) async throws -> URL
    func getJob(id: Int) async throws -> JobRecord
    func getJobLog(id: Int) async throws -> JobLogResponse
    func downloadJobLog(id: Int) async throws -> URL
    func retryJob(id: Int, dryRun: Bool) async throws -> ActionResponse
    func retryFailedJobPaths(id: Int, dryRun: Bool) async throws -> ActionResponse
    func getDoctor() async throws -> DoctorResponse
    func getProgress() async throws -> BackupProgress
    func getPBSStatus() async throws -> PBSStatus
    func runBackup(pair: String?, dryRun: Bool) async throws -> ActionResponse
    func cancelBackup() async throws -> ActionResponse
    func startCloudTransfer(source: String, destination: String) async throws -> ActionResponse
    func runPBS(target: String?) async throws -> ActionResponse
    func cancelPBS() async throws -> ActionResponse
    func pauseScheduler(minutes: Int) async throws -> SchedulerControl
    func resumeScheduler() async throws -> SchedulerControl
    func registerPushDevice(token: String, environment: String, appVersion: String) async throws -> PushRegistrationResponse
    func unregisterPushDevice(token: String) async throws -> PushRegistrationResponse
    func getPushStatus() async throws -> PushStatus
    func testPushNotification() async throws -> ActionResponse
    func getRecoveryPass(includePaths: Bool) async throws -> RecoveryPassResponse
    func getRecoveryCalendar(days: Int) async throws -> RecoveryCalendarResponse
    func getRecoveryPolicies() async throws -> RecoveryPoliciesResponse
    func getRecoveryQuarantine() async throws -> RecoveryQuarantineResponse
    func browseRecovery(identity: String, path: String) async throws -> RecoveryBrowseResponse
    func startSelectiveRestore(_ request: SelectiveRestoreRequest) async throws -> SelectiveRestoreResponse
    func acknowledgeRecoveryQuarantine(identity: String, currentPassword: String) async throws -> ActionResponse
    func downloadRecoveryPass(includePaths: Bool) async throws -> URL
    func downloadRecoveryHandover(_ request: RecoveryHandoverRequest) async throws -> URL
    func getRecoveryPoints(identity: String) async throws -> RecoveryPointsResponse
    func createFullSnapshot(_ request: FullSnapshotRequest) async throws -> SelectiveRestoreResponse
    func restoreFullSnapshot(pointID: String, request: FullSnapshotRequest) async throws -> SelectiveRestoreResponse
    func previewRecoveryRescue(_ request: RecoveryRescueRequest) async throws -> RecoveryRescuePreview
    func importRecoveryRescue(_ request: RecoveryRescueRequest) async throws -> RecoveryRescueImport
    func browseRecoveryPoint(identity: String, pointID: String, path: String) async throws -> RecoveryPointBrowseResponse
    func getRecoveryDiff(identity: String, fromPoint: String, toPoint: String) async throws -> RecoveryDiffResponse
    func createVaultUpload(_ request: VaultUploadRequest) async throws -> VaultUploadStatus
    func uploadVaultChunk(uploadID: String, offset: Int64, data: Data) async throws -> VaultUploadStatus
    func completeVaultUpload(uploadID: String) async throws -> VaultUploadStatus
    func getVaultUpload(uploadID: String) async throws -> VaultUploadStatus
    func getVaultLibrary(identity: String?) async throws -> VaultLibraryResponse
    func downloadVaultItem(id: String, filename: String) async throws -> URL
    func createVaultFilesGrant() async throws -> VaultFilesGrant
    func getLockdownStatus() async throws -> LockdownStatusResponse
    func activateLockdown(password: String, reason: String) async throws -> LockdownActivationResponse
    func releaseLockdown(password: String) async throws -> LockdownReleaseResponse
    func getObjectLockReport(refresh: Bool) async throws -> ObjectLockReportResponse
    func getBitrotScrubStatus() async throws -> BitrotScrubStatusResponse
    func startBitrotScrub(pairs: [String]?) async throws -> ActionResponse
    func getBootDrillStatus() async throws -> BootDrillStatusResponse
    func startBootDrill() async throws -> BootDrillStartResponse
    func getPairConflicts(name: String) async throws -> PairConflictsResponse
    func resolvePairConflict(name: String, basePath: String, choice: String, password: String?) async throws -> ConflictResolveResponse
    func getStagingDiff(recoveryID: String, path: String) async throws -> TextDiffResponse
    func getCloudQuota(refresh: Bool) async throws -> CloudQuotaResponse
    func getRansomwareStatus() async throws -> RansomwareStatusResponse
    func initPairCanary(pair: String, filename: String?, currentPassword: String?) async throws -> CanaryInitResponse
    func verifyPairCanary(pairName: String) async throws -> CanaryVerifyResponse
    func browseTimeTravel(identity: String, pointID: String, path: String) async throws -> TimeTravelBrowseResponse
    func getTimeTravelHistory(identity: String, path: String) async throws -> TimeTravelHistoryResponse
    func getTimeTravelDiff(identity: String, path: String, fromPoint: String, toPoint: String) async throws -> TextDiffResponse
    func getCryptCandidates() async throws -> CryptCandidatesResponse
    func createCryptRemote(_ request: CryptCreateRequest) async throws -> CryptCreateResponse
    func verifyCryptRemote(name: String) async throws -> CryptVerifyResponse
    func previewPairVersions(pair: String) async throws -> VersionsPreviewResponse
    func prunePairVersions(pair: String, password: String) async throws -> VersionsPreviewResponse
    func getBandwidthHeatmap(days: Int) async throws -> BandwidthHeatmapResponse
    func getBandwidthSuggestions() async throws -> BandwidthSuggestionsResponse
    func streamProgress(onUpdate: @escaping (BackupProgress) async -> Void) async throws
    func getSessions() async throws -> DeviceSessionsResponse
    func revokeSession(sid: String) async throws -> SessionRevokeResponse
    func revokeOtherSessions() async throws -> SessionRevokeOthersResponse
    func logout() async throws -> LogoutResult
    func clearLocalSession()
    func setSessionPersistence(_ enabled: Bool)
    func deferSessionPersistenceUntilAccepted()
}

extension APIClientProtocol {
    func searchBrowse(path: String, query: String, isRemote: Bool) async throws -> BrowseResponse {
        if isRemote { return try await browseRemote(path: path) }
        return try await browseLocal(path: path)
    }

    func retryFailedJobPaths(id: Int, dryRun: Bool) async throws -> ActionResponse {
        throw APIError.serverFeatureUnavailable(feature: "Fehlgeschlagene Datenwege wiederholen")
    }

    func getLockdownStatus() async throws -> LockdownStatusResponse { LockdownStatusResponse(active: false) }
    func activateLockdown(password: String, reason: String) async throws -> LockdownActivationResponse { throw APIError.serverFeatureUnavailable(feature: "Notfall-Lockdown") }
    func releaseLockdown(password: String) async throws -> LockdownReleaseResponse { throw APIError.serverFeatureUnavailable(feature: "Notfall-Lockdown") }
    func getObjectLockReport(refresh: Bool) async throws -> ObjectLockReportResponse { throw APIError.serverFeatureUnavailable(feature: "S3-Object-Lock-Siegel") }
    func getBitrotScrubStatus() async throws -> BitrotScrubStatusResponse { throw APIError.serverFeatureUnavailable(feature: "Bitrot-Scrub") }
    func startBitrotScrub(pairs: [String]?) async throws -> ActionResponse { throw APIError.serverFeatureUnavailable(feature: "Bitrot-Scrub") }
    func getBootDrillStatus() async throws -> BootDrillStatusResponse { throw APIError.serverFeatureUnavailable(feature: "PBS-Boot-Drill") }
    func startBootDrill() async throws -> BootDrillStartResponse { throw APIError.serverFeatureUnavailable(feature: "PBS-Boot-Drill") }
    func getPairConflicts(name: String) async throws -> PairConflictsResponse { throw APIError.serverFeatureUnavailable(feature: "Bisync-Konfliktauflösung") }
    func resolvePairConflict(name: String, basePath: String, choice: String, password: String?) async throws -> ConflictResolveResponse { throw APIError.serverFeatureUnavailable(feature: "Bisync-Konfliktauflösung") }
    func getStagingDiff(recoveryID: String, path: String) async throws -> TextDiffResponse { throw APIError.serverFeatureUnavailable(feature: "Restore-Diff") }
    func getCloudQuota(refresh: Bool) async throws -> CloudQuotaResponse { throw APIError.serverFeatureUnavailable(feature: "Cloud-Kontingent & Egress-Wächter") }
    func getRansomwareStatus() async throws -> RansomwareStatusResponse { throw APIError.serverFeatureUnavailable(feature: "Ransomware-Früherkennung") }
    func initPairCanary(pair: String, filename: String?, currentPassword: String?) async throws -> CanaryInitResponse { throw APIError.serverFeatureUnavailable(feature: "Canary-Schutz") }
    func verifyPairCanary(pairName: String) async throws -> CanaryVerifyResponse { throw APIError.serverFeatureUnavailable(feature: "Canary-Schutz") }
    func browseTimeTravel(identity: String, pointID: String, path: String) async throws -> TimeTravelBrowseResponse { throw APIError.serverFeatureUnavailable(feature: "Zeitreise-Browser") }
    func getTimeTravelHistory(identity: String, path: String) async throws -> TimeTravelHistoryResponse { throw APIError.serverFeatureUnavailable(feature: "Zeitreise-Browser") }
    func getTimeTravelDiff(identity: String, path: String, fromPoint: String, toPoint: String) async throws -> TextDiffResponse { throw APIError.serverFeatureUnavailable(feature: "Zeitreise-Diff") }
    func getCryptCandidates() async throws -> CryptCandidatesResponse { throw APIError.serverFeatureUnavailable(feature: "Zero-Knowledge Crypt-Assistent") }
    func createCryptRemote(_ request: CryptCreateRequest) async throws -> CryptCreateResponse { throw APIError.serverFeatureUnavailable(feature: "Zero-Knowledge Crypt-Assistent") }
    func verifyCryptRemote(name: String) async throws -> CryptVerifyResponse { throw APIError.serverFeatureUnavailable(feature: "Zero-Knowledge Crypt-Assistent") }
    func previewPairVersions(pair: String) async throws -> VersionsPreviewResponse { throw APIError.serverFeatureUnavailable(feature: "Versionsverwaltung (GFS)") }
    func prunePairVersions(pair: String, password: String) async throws -> VersionsPreviewResponse { throw APIError.serverFeatureUnavailable(feature: "Versionsverwaltung (GFS)") }
    func getBandwidthHeatmap(days: Int) async throws -> BandwidthHeatmapResponse { throw APIError.serverFeatureUnavailable(feature: "Bandbreiten-Heatmap") }
    func getBandwidthSuggestions() async throws -> BandwidthSuggestionsResponse { throw APIError.serverFeatureUnavailable(feature: "Zeitfenster-Vorschläge") }
    func streamProgress(onUpdate: @escaping (BackupProgress) async -> Void) async throws { throw APIError.serverFeatureUnavailable(feature: "Live-Fortschrittsstream") }
    func getSessions() async throws -> DeviceSessionsResponse { throw APIError.serverFeatureUnavailable(feature: "Gerätesitzungen") }
    func revokeSession(sid: String) async throws -> SessionRevokeResponse { throw APIError.serverFeatureUnavailable(feature: "Gerätesitzungen") }
    func revokeOtherSessions() async throws -> SessionRevokeOthersResponse { throw APIError.serverFeatureUnavailable(feature: "Gerätesitzungen") }
    func getRecoveryStaging() async throws -> RecoveryStagingResponse { throw APIError.serverFeatureUnavailable(feature: "Recovery-Staging") }
    func downloadRecoveryStagingArchive(recoveryID: String) async throws -> URL { throw APIError.serverFeatureUnavailable(feature: "Recovery-Staging") }
    func removeRecoveryStaging(id: String, currentPassword: String) async throws -> ActionResponse { throw APIError.invalidResponse }
    func removeVaultLocalCopy(uploadID: String, currentPassword: String) async throws -> ActionResponse { throw APIError.invalidResponse }
    func getRemoteProviders() async throws -> RemoteProvidersResponse { throw APIError.serverFeatureUnavailable(feature: "Neue Remotes") }
    func startRemoteSetup(_ request: RemoteSetupStart) async throws -> RemoteSetupSession {
        try await startRemoteSetup(name: request.name, provider: request.provider)
    }
    func startRemoteSetup(name: String, provider: String) async throws -> RemoteSetupSession { throw APIError.invalidResponse }
    func answerRemoteSetup(id: String, answer: String, step: Int) async throws -> RemoteSetupSession { throw APIError.invalidResponse }
    func saveRemoteSetup(id: String) async throws -> RemoteSetupSaved { throw APIError.invalidResponse }
    func cancelRemoteSetup(id: String) async throws {}
    func setSessionPersistence(_ enabled: Bool) {}
    func deferSessionPersistenceUntilAccepted() {}
    func exchangeWebAuthnToken(_ token: String, verifier: String) async throws {
        throw APIError.loginSecurityFailed
    }

    func getWebAuthnCredentials() async throws -> WebAuthnCredentialsResponse {
        throw APIError.serverFeatureUnavailable(feature: "Passkey-Verwaltung in der App")
    }

    func createNativeWebAuthnRegistration(
        method: String,
        label: String,
        appChallenge: String,
        currentPassword: String
    ) async throws -> NativeWebAuthnRegistrationTicket {
        throw APIError.serverFeatureUnavailable(feature: "Passkey-Erstellung in der App")
    }

    func getStorageComposition(pair: String, side: String, forceRefresh: Bool) async throws -> StorageCompositionResponse {
        throw APIError.invalidResponse
    }

    func createDirectory(kind: String, parent: String, name: String) async throws -> CreateDirectoryResponse {
        throw APIError.invalidResponse
    }

    func registerPushDevice(token: String, environment: String, appVersion: String) async throws -> PushRegistrationResponse {
        throw APIError.invalidResponse
    }

    func unregisterPushDevice(token: String) async throws -> PushRegistrationResponse {
        throw APIError.invalidResponse
    }

    func getPushStatus() async throws -> PushStatus {
        throw APIError.invalidResponse
    }

    func testPushNotification() async throws -> ActionResponse {
        throw APIError.invalidResponse
    }

    func getRecoveryPass(includePaths: Bool) async throws -> RecoveryPassResponse { throw APIError.invalidResponse }
    func getRecoveryCalendar(days: Int) async throws -> RecoveryCalendarResponse { throw APIError.invalidResponse }
    func getRecoveryPolicies() async throws -> RecoveryPoliciesResponse { throw APIError.invalidResponse }
    func getRecoveryQuarantine() async throws -> RecoveryQuarantineResponse { throw APIError.invalidResponse }
    func browseRecovery(identity: String, path: String) async throws -> RecoveryBrowseResponse { throw APIError.invalidResponse }
    func startSelectiveRestore(_ request: SelectiveRestoreRequest) async throws -> SelectiveRestoreResponse { throw APIError.invalidResponse }
    func acknowledgeRecoveryQuarantine(identity: String, currentPassword: String) async throws -> ActionResponse { throw APIError.invalidResponse }
    func downloadRecoveryPass(includePaths: Bool) async throws -> URL { throw APIError.invalidResponse }
    func downloadRecoveryHandover(_ request: RecoveryHandoverRequest) async throws -> URL { throw APIError.invalidResponse }
    func getRecoveryPoints(identity: String) async throws -> RecoveryPointsResponse { throw APIError.invalidResponse }
    func createFullSnapshot(_ request: FullSnapshotRequest) async throws -> SelectiveRestoreResponse { throw APIError.invalidResponse }
    func restoreFullSnapshot(pointID: String, request: FullSnapshotRequest) async throws -> SelectiveRestoreResponse { throw APIError.invalidResponse }
    func previewRecoveryRescue(_ request: RecoveryRescueRequest) async throws -> RecoveryRescuePreview { throw APIError.invalidResponse }
    func importRecoveryRescue(_ request: RecoveryRescueRequest) async throws -> RecoveryRescueImport { throw APIError.invalidResponse }
    func browseRecoveryPoint(identity: String, pointID: String, path: String) async throws -> RecoveryPointBrowseResponse { throw APIError.invalidResponse }
    func getRecoveryDiff(identity: String, fromPoint: String, toPoint: String) async throws -> RecoveryDiffResponse { throw APIError.invalidResponse }
    func createVaultUpload(_ request: VaultUploadRequest) async throws -> VaultUploadStatus { throw APIError.invalidResponse }
    func uploadVaultChunk(uploadID: String, offset: Int64, data: Data) async throws -> VaultUploadStatus { throw APIError.invalidResponse }
    func completeVaultUpload(uploadID: String) async throws -> VaultUploadStatus { throw APIError.invalidResponse }
    func getVaultUpload(uploadID: String) async throws -> VaultUploadStatus { throw APIError.invalidResponse }
    func getVaultLibrary(identity: String?) async throws -> VaultLibraryResponse { throw APIError.invalidResponse }
    func downloadVaultItem(id: String, filename: String) async throws -> URL { throw APIError.invalidResponse }
    func createVaultFilesGrant() async throws -> VaultFilesGrant { throw APIError.serverFeatureUnavailable(feature: "Dateien-App") }
    func startCloudTransfer(source: String, destination: String) async throws -> ActionResponse { throw APIError.serverFeatureUnavailable(feature: "Cloud-Umzug") }
}

struct NativeLoginChallenge: Decodable, Equatable {
    let status: String
    let loginCSRF: String

    private enum CodingKeys: String, CodingKey {
        case status
        case loginCSRF = "login_csrf"
    }
}

struct NativeLoginResponse: Decodable, Equatable {
    let status: String
    let retryAfterSeconds: Int?

    private enum CodingKeys: String, CodingKey {
        case status
        case retryAfterSeconds = "retry_after_seconds"
    }
}

private struct NativeLoginRequest: Encodable {
    let username: String
    let password: String
    let loginCSRF: String

    private enum CodingKeys: String, CodingKey {
        case username, password
        case loginCSRF = "login_csrf"
    }
}

private struct NativeWebAuthnExchangeRequest: Encodable {
    let token: String
    let verifier: String
}

struct WebAuthnCredential: Decodable, Identifiable, Equatable {
    let id: String
    let method: String
    let label: String
    let createdAt: Double
    let lastUsedAt: Double?
    let backedUp: Bool

    private enum CodingKeys: String, CodingKey {
        case id, method, label
        case createdAt = "created_at"
        case lastUsedAt = "last_used_at"
        case backedUp = "backed_up"
    }
}

struct WebAuthnCredentialsResponse: Decodable, Equatable {
    let credentials: [WebAuthnCredential]
}

struct NativeWebAuthnRegistrationTicket: Decodable, Equatable {
    let registrationToken: String
    let expiresInSeconds: Int

    private enum CodingKeys: String, CodingKey {
        case registrationToken = "registration_token"
        case expiresInSeconds = "expires_in_seconds"
    }
}

private struct NativeWebAuthnRegistrationRequest: Encodable {
    let method: String
    let label: String
    let appChallenge: String
    let currentPassword: String

    private enum CodingKeys: String, CodingKey {
        case method, label
        case appChallenge = "app_challenge"
        case currentPassword = "current_password"
    }
}

final class APIClient: APIClientProtocol {
    static let sessionCookie = "rclone_sync_session"
    static let csrfCookie = "rclone_sync_csrf"

    let baseURL: URL
    private let session: URLSession
    private let loginSession: URLSession
    private let lifecycleSession: URLSession
    private let vaultDownloadSession: URLSession
    private let originPolicy: APIOriginPolicy
    private let cookieStorage: HTTPCookieStorage
    private let decoder: JSONDecoder
    private let sessionPersistence: (any SessionPersisting)?
    private let persistenceLock = NSRecursiveLock()
    private var remembersSession = true
    private var persistedSessionValue: String?

    init(
        baseURL: URL,
        session: URLSession? = nil,
        loginSession: URLSession? = nil,
        cookieStorage: HTTPCookieStorage? = nil,
        sessionPersistence: (any SessionPersisting)? = nil,
        waitsForConnectivity: Bool = true,
        resourceTimeout: TimeInterval = 90
    ) {
        self.baseURL = baseURL
        let originPolicy = APIOriginPolicy(baseURL: baseURL)
        self.originPolicy = originPolicy
        // Cookies have no port isolation. Never share a production jar across
        // servers; persist only under the complete normalized server URL.
        let cookieStorage = cookieStorage ?? URLSessionConfiguration.ephemeral.httpCookieStorage!
        self.cookieStorage = cookieStorage
        self.sessionPersistence = sessionPersistence ?? (session == nil ? SessionCookieStore() : nil)
        let configuration = URLSessionConfiguration.default
        configuration.httpCookieStorage = cookieStorage
        configuration.httpShouldSetCookies = true
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        // Local-network privacy can briefly leave a request without a usable
        // route while iOS presents its permission dialog. Keep the request alive
        // long enough to continue after approval, but retain a bounded resource
        // timeout and the login screen's explicit cancel action.
        configuration.waitsForConnectivity = waitsForConnectivity
        configuration.timeoutIntervalForRequest = 15
        configuration.timeoutIntervalForResource = resourceTimeout
        self.session = session ?? URLSession(configuration: configuration, delegate: originPolicy, delegateQueue: nil)

        if let loginSession {
            self.loginSession = loginSession
        } else if let session {
            // Injected sessions retain their transport settings; every task
            // still receives the same origin policy as production sessions.
            self.loginSession = session
        } else {
            let loginConfiguration = URLSessionConfiguration.ephemeral
            loginConfiguration.httpCookieStorage = cookieStorage
            loginConfiguration.httpShouldSetCookies = true
            loginConfiguration.requestCachePolicy = .reloadIgnoringLocalCacheData
            // A login must never remain behind iOS' connectivity waiting state
            // for the general 90-second resource timeout. Local-network access
            // either succeeds promptly or returns an actionable error for retry.
            loginConfiguration.waitsForConnectivity = false
            loginConfiguration.timeoutIntervalForRequest = 8
            loginConfiguration.timeoutIntervalForResource = 12
            self.loginSession = URLSession(configuration: loginConfiguration, delegate: originPolicy, delegateQueue: nil)
        }
        if let session {
            self.lifecycleSession = session
        } else {
            let lifecycleConfiguration = URLSessionConfiguration.ephemeral
            lifecycleConfiguration.httpCookieStorage = cookieStorage
            lifecycleConfiguration.httpShouldSetCookies = true
            lifecycleConfiguration.requestCachePolicy = .reloadIgnoringLocalCacheData
            lifecycleConfiguration.waitsForConnectivity = false
            lifecycleConfiguration.timeoutIntervalForRequest = 4
            lifecycleConfiguration.timeoutIntervalForResource = 6
            self.lifecycleSession = URLSession(configuration: lifecycleConfiguration, delegate: originPolicy, delegateQueue: nil)
        }
        self.decoder = JSONDecoder()
        if let session {
            self.vaultDownloadSession = session
        } else {
            let recoveryConfiguration = URLSessionConfiguration.ephemeral
            recoveryConfiguration.httpCookieStorage = cookieStorage
            recoveryConfiguration.httpShouldSetCookies = true
            recoveryConfiguration.requestCachePolicy = .reloadIgnoringLocalCacheData
            // A missing local Vault blob is first read back and hashed by the
            // server (bounded at 900s), then streamed to the device.
            recoveryConfiguration.timeoutIntervalForRequest = 960
            recoveryConfiguration.timeoutIntervalForResource = 1800
            recoveryConfiguration.waitsForConnectivity = false
            self.vaultDownloadSession = URLSession(configuration: recoveryConfiguration, delegate: originPolicy, delegateQueue: nil)
        }
        if baseURL.scheme?.lowercased() == "https" {
            let restored = self.sessionPersistence?.load(for: baseURL) ?? []
            persistedSessionValue = restored.first(where: { $0.name == Self.sessionCookie })?.value
            restored.forEach(cookieStorage.setCookie)
        } else {
            // Remove credentials saved by older versions before any request.
            self.sessionPersistence?.remove(for: baseURL)
            clearCookies()
        }
    }

    static func normalizedServerURL(_ rawValue: String) throws -> URL {
        var value = rawValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let suppliedScheme = value.contains("://")
        if !suppliedScheme {
            guard let host = URLComponents(string: "//" + value)?.host else {
                throw APIError.invalidServer
            }
            value = (isLocalHost(host) ? "http://" : "https://") + value
        }
        guard var components = URLComponents(string: value),
              let scheme = components.scheme?.lowercased(),
              ["http", "https"].contains(scheme),
              components.host != nil,
              components.user == nil,
              components.password == nil else {
            throw APIError.invalidServer
        }
        let normalizedPath = components.percentEncodedPath
            .split(separator: "/", omittingEmptySubsequences: true)
            .joined(separator: "/")
        components.percentEncodedPath = normalizedPath.isEmpty ? "" : "/" + normalizedPath
        components.query = nil
        components.fragment = nil
        components.scheme = scheme
        guard let url = components.url, APIServerOrigin(url) != nil else { throw APIError.invalidServer }
        return url
    }

    static func requiresExplicitInsecureTransportConfirmation(_ url: URL) -> Bool {
        url.scheme?.lowercased() == "http"
    }

    private static func isLocalHost(_ host: String) -> Bool {
        let normalized = host.lowercased()
        if normalized.contains(":") {
            let literal = normalized.trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
            let address = String(literal.split(separator: "%", maxSplits: 1)[0])
            var parsed = in6_addr()
            guard address.withCString({ inet_pton(AF_INET6, $0, &parsed) }) == 1 else { return false }
            let bytes = withUnsafeBytes(of: &parsed) { Array($0) }
            return bytes.dropLast().allSatisfy { $0 == 0 } && bytes.last == 1
                || bytes[0] & 0xfe == 0xfc
                || (bytes[0] == 0xfe && bytes[1] & 0xc0 == 0x80)
        }
        if normalized == "localhost" || normalized.hasSuffix(".local") || !normalized.contains(".") {
            return true
        }
        let parts = normalized.split(separator: ".", omittingEmptySubsequences: false)
        let octets = parts.compactMap { UInt8($0) }
        if parts.count == 4 && octets.count == 4 {
            return octets[0] == 10
                || octets[0] == 127
                || (octets[0] == 169 && octets[1] == 254)
                || (octets[0] == 172 && (16...31).contains(octets[1]))
                || (octets[0] == 192 && octets[1] == 168)
        }
        return false
    }

    func login(username: String, password: String) async throws {
        clearCookies()
        var challengeRequest = URLRequest(url: try url(for: "/api/auth/login"))
        challengeRequest.httpMethod = "GET"
        challengeRequest.timeoutInterval = 8
        let challenge: NativeLoginChallenge
        do {
            challenge = try await sendLogin(challengeRequest)
        } catch APIError.server(let status, _) where status == 404 || status == 405 {
            try await loginLegacy(username: username, password: password)
            persistSession()
            return
        }
        guard challenge.status == "csrf_ready", !challenge.loginCSRF.isEmpty else {
            throw APIError.loginSecurityFailed
        }

        var request = URLRequest(url: try url(for: "/api/auth/login"))
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue(origin, forHTTPHeaderField: "Origin")
        request.timeoutInterval = 8
        request.httpBody = try JSONEncoder().encode(
            NativeLoginRequest(
                username: username,
                password: password,
                loginCSRF: challenge.loginCSRF
            )
        )

        let (data, response) = try await performDataRequest(request, using: loginSession)
        guard let http = response as? HTTPURLResponse else { throw APIError.invalidResponse }
        guard let result = try? decoder.decode(NativeLoginResponse.self, from: data) else {
            throw APIError.incompatibleResponse(resource: "Anmeldung")
        }
        switch result.status {
        case "success" where (200..<300).contains(http.statusCode):
            break
        case "invalid_credentials":
            throw APIError.loginFailed
        case "rate_limited":
            let headerSeconds = Int(http.value(forHTTPHeaderField: "Retry-After") ?? "")
            throw APIError.loginRateLimited(
                retryAfterSeconds: max(1, result.retryAfterSeconds ?? headerSeconds ?? 1)
            )
        case "csrf_failed", "origin_failed":
            throw APIError.loginSecurityFailed
        default:
            throw APIError.server(
                status: http.statusCode,
                message: "Der Server unterstützt die sichere native Anmeldung nicht vollständig."
            )
        }
        guard cookie(named: Self.sessionCookie) != nil else { throw APIError.loginFailed }
        persistSession()
    }

    func exchangeWebAuthnToken(_ token: String, verifier: String) async throws {
        clearCookies()
        var request = URLRequest(url: try url(for: "/api/webauthn/native/exchange"))
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue(origin, forHTTPHeaderField: "Origin")
        request.timeoutInterval = 8
        request.httpBody = try JSONEncoder().encode(
            NativeWebAuthnExchangeRequest(token: token, verifier: verifier)
        )
        let (data, response) = try await performDataRequest(request, using: loginSession)
        guard let http = response as? HTTPURLResponse else { throw APIError.invalidResponse }
        guard let result = try? decoder.decode(NativeLoginResponse.self, from: data),
              result.status == "success",
              (200..<300).contains(http.statusCode),
              cookie(named: Self.sessionCookie) != nil else {
            throw APIError.loginSecurityFailed
        }
        persistSession()
    }

    func getWebAuthnCredentials() async throws -> WebAuthnCredentialsResponse {
        var request = URLRequest(url: try url(for: "/api/webauthn/credentials"))
        request.httpMethod = "GET"
        try addCSRF(to: &request)
        return try await send(request)
    }

    func createNativeWebAuthnRegistration(
        method: String,
        label: String,
        appChallenge: String,
        currentPassword: String
    ) async throws -> NativeWebAuthnRegistrationTicket {
        do {
            return try await post(
                "/api/webauthn/native/registration/ticket",
                body: NativeWebAuthnRegistrationRequest(
                    method: method,
                    label: label,
                    appChallenge: appChallenge,
                    currentPassword: currentPassword
                )
            )
        } catch APIError.server(let status, _) where status == 404 || status == 405 {
            throw APIError.serverFeatureUnavailable(feature: "Passkey-Erstellung in der App")
        }
    }

    private func loginLegacy(username: String, password: String) async throws {
        var challengeRequest = URLRequest(url: try url(for: "/login"))
        challengeRequest.httpMethod = "GET"
        challengeRequest.timeoutInterval = 8
        let (challengeData, challengeResponse) = try await performDataRequest(challengeRequest, using: loginSession)
        guard let challengeHTTP = challengeResponse as? HTTPURLResponse,
              (200..<300).contains(challengeHTTP.statusCode),
              let loginCSRF = Self.loginCSRFToken(from: challengeData) else {
            throw APIError.loginSecurityFailed
        }

        var request = URLRequest(url: try url(for: "/login"))
        request.httpMethod = "POST"
        request.timeoutInterval = 8
        request.setValue("application/x-www-form-urlencoded", forHTTPHeaderField: "Content-Type")
        request.setValue("text/html", forHTTPHeaderField: "Accept")
        request.setValue(origin, forHTTPHeaderField: "Origin")
        request.httpBody = Data(
            [
                "username=\(Self.formEncode(username))",
                "password=\(Self.formEncode(password))",
                "login_csrf=\(Self.formEncode(loginCSRF))"
            ].joined(separator: "&").utf8
        )

        let (_, response) = try await performDataRequest(request, using: loginSession)
        guard let http = response as? HTTPURLResponse,
              (200..<400).contains(http.statusCode),
              cookie(named: Self.sessionCookie) != nil else {
            throw APIError.loginFailed
        }
    }

    func getOverview() async throws -> OverviewResponse {
        try await get("/api/diagnostics/overview")
    }

    func getStorage(includeSizes: Bool = true, forceRefresh: Bool = false) async throws -> StorageOverview {
        try await get(
            "/api/storage/overview?include_remote=\(includeSizes ? "true" : "false")&refresh_sizes=\(forceRefresh ? "true" : "false")",
            // The backend owns a bounded 70-second aggregate measurement deadline.
            // Keep 15 seconds for HTTP serialization and a busy local network.
            timeout: includeSizes ? 85 : nil
        )
    }

    func getConfig() async throws -> ConfigSnapshot {
        try await get("/api/config")
    }

    func registerPushDevice(token: String, environment: String, appVersion: String) async throws -> PushRegistrationResponse {
        try await post(
            "/api/push/devices",
            body: PushDeviceRegistration(token: token, environment: environment, appVersion: appVersion),
            using: lifecycleSession,
            timeout: 4
        )
    }

    func unregisterPushDevice(token: String) async throws -> PushRegistrationResponse {
        try await delete(
            "/api/push/devices",
            body: PushDeviceRemoval(token: token),
            using: lifecycleSession,
            timeout: 4
        )
    }

    func getPushStatus() async throws -> PushStatus {
        try await get("/api/push/status")
    }

    func testPushNotification() async throws -> ActionResponse {
        try await post("/api/push/test")
    }

    func getStorageComposition(
        pair: String,
        side: String,
        forceRefresh: Bool = false
    ) async throws -> StorageCompositionResponse {
        try await get(
            "/api/storage/composition?pair=\(Self.queryEncode(pair))&side=\(Self.queryEncode(side))&refresh=\(forceRefresh ? "true" : "false")",
            timeout: 75
        )
    }

    func getRecoveryPass(includePaths: Bool = false) async throws -> RecoveryPassResponse {
        try await get("/api/recovery/pass?include_paths=\(includePaths ? "true" : "false")")
    }

    func getRecoveryCalendar(days: Int = 90) async throws -> RecoveryCalendarResponse {
        try await get("/api/recovery/calendar?days=\(max(7, min(days, 366)))")
    }

    func getRecoveryPolicies() async throws -> RecoveryPoliciesResponse {
        try await get("/api/recovery/policies")
    }

    func getRecoveryQuarantine() async throws -> RecoveryQuarantineResponse {
        try await get("/api/recovery/quarantine")
    }

    func browseRecovery(identity: String, path: String = "") async throws -> RecoveryBrowseResponse {
        try await get(
            "/api/recovery/browse?identity=\(Self.queryEncode(identity))&path=\(Self.queryEncode(path))"
        )
    }

    func startSelectiveRestore(_ request: SelectiveRestoreRequest) async throws -> SelectiveRestoreResponse {
        try await post("/api/recovery/restore", body: request)
    }

    func acknowledgeRecoveryQuarantine(identity: String, currentPassword: String) async throws -> ActionResponse {
        try await post(
            "/api/recovery/quarantine/\(Self.pathEncode(identity))/acknowledge",
            body: RecoveryReauthenticationRequest(currentPassword: currentPassword)
        )
    }

    func downloadRecoveryPass(includePaths: Bool = false) async throws -> URL {
        try await download(
            "/api/recovery/pass/export?include_paths=\(includePaths ? "true" : "false")",
            filename: "recovery-pass-\(UUID().uuidString).json"
        )
    }

    func downloadRecoveryHandover(_ request: RecoveryHandoverRequest) async throws -> URL {
        try await postDownload(
            "/api/recovery/handover",
            body: request,
            filename: "recovery-handover-\(UUID().uuidString).encrypted.json"
        )
    }

    func createFullSnapshot(_ request: FullSnapshotRequest) async throws -> SelectiveRestoreResponse {
        try await post("/api/recovery/snapshots", body: request)
    }

    func restoreFullSnapshot(pointID: String, request: FullSnapshotRequest) async throws -> SelectiveRestoreResponse {
        try await post("/api/recovery/points/\(Self.pathEncode(pointID))/restore", body: request)
    }

    func previewRecoveryRescue(_ request: RecoveryRescueRequest) async throws -> RecoveryRescuePreview {
        try await post("/api/recovery/handover/preview", body: request)
    }

    func importRecoveryRescue(_ request: RecoveryRescueRequest) async throws -> RecoveryRescueImport {
        try await post("/api/recovery/handover/import", body: request)
    }

    func getRecoveryPoints(identity: String) async throws -> RecoveryPointsResponse {
        do {
            return try await get("/api/recovery/points?identity=\(Self.queryEncode(identity))", timeout: 75)
        } catch APIError.server(let status, let message)
            where Self.isMissingCreateDirectoryEndpoint(status: status, message: message) {
            throw APIError.serverFeatureUnavailable(feature: "Recovery-Zeitreise")
        }
    }

    func browseRecoveryPoint(
        identity: String,
        pointID: String,
        path: String = ""
    ) async throws -> RecoveryPointBrowseResponse {
        try await get(
            "/api/recovery/points/\(Self.pathEncode(pointID))/browse?identity=\(Self.queryEncode(identity))&path=\(Self.queryEncode(path))",
            timeout: 75
        )
    }

    func getRecoveryDiff(
        identity: String,
        fromPoint: String,
        toPoint: String = "current"
    ) async throws -> RecoveryDiffResponse {
        try await get(
            "/api/recovery/diff?identity=\(Self.queryEncode(identity))&from_point=\(Self.queryEncode(fromPoint))&to_point=\(Self.queryEncode(toPoint))",
            timeout: 180
        )
    }

    func createVaultUpload(_ request: VaultUploadRequest) async throws -> VaultUploadStatus {
        do {
            return try await post("/api/vault/uploads", body: request, timeout: 30)
        } catch APIError.server(let status, let message)
            where Self.isMissingCreateDirectoryEndpoint(status: status, message: message) {
            throw APIError.serverFeatureUnavailable(feature: "Geräte-Vault")
        }
    }

    func uploadVaultChunk(
        uploadID: String,
        offset: Int64,
        data: Data
    ) async throws -> VaultUploadStatus {
        var request = URLRequest(
            url: try url(for: "/api/vault/uploads/\(Self.pathEncode(uploadID))?offset=\(offset)")
        )
        request.httpMethod = "PUT"
        request.setValue("application/octet-stream", forHTTPHeaderField: "Content-Type")
        request.setValue(origin, forHTTPHeaderField: "Origin")
        request.timeoutInterval = 120
        try addCSRF(to: &request)
        request.httpBody = data
        return try await send(request)
    }

    func completeVaultUpload(uploadID: String) async throws -> VaultUploadStatus {
        let response: VaultUploadStatus = try await post(
            "/api/vault/uploads/\(Self.pathEncode(uploadID))/complete"
        )
        return response
    }

    func getVaultUpload(uploadID: String) async throws -> VaultUploadStatus {
        try await get("/api/vault/uploads/\(Self.pathEncode(uploadID))")
    }

    func getVaultLibrary(identity: String? = nil) async throws -> VaultLibraryResponse {
        let suffix = identity.map { "?identity=\(Self.queryEncode($0))" } ?? ""
        return try await get("/api/vault/library\(suffix)")
    }

    func downloadVaultItem(id: String, filename: String) async throws -> URL {
        try await download(
            "/api/vault/library/\(Self.pathEncode(id))/download",
            filename: "vault-\(UUID().uuidString)-\(filename)",
            using: vaultDownloadSession,
            timeout: 960
        )
    }

    func createVaultFilesGrant() async throws -> VaultFilesGrant {
        do {
            return try await post("/api/vault-files/grant")
        } catch APIError.server(status: 404, message: _) {
            throw APIError.serverFeatureUnavailable(feature: "Dateien-App")
        }
    }

    func getJobDefinitions() async throws -> [JobDefinition] {
        try await get("/api/jobs/definitions")
    }

    func updateConfig(
        _ config: ConfigSnapshot,
        currentPassword: String? = nil
    ) async throws -> ConfigSaveResponse {
        try await put(
            "/api/config",
            body: ConfigUpdateRequest(config: config, currentPassword: currentPassword)
        )
    }

    func getJobDefinitionPlan(id: String, dryRun: Bool = true) async throws -> JobPlan {
        try await get(
            "/api/jobs/definitions/\(Self.pathEncode(id))/plan?dry_run=\(dryRun)"
        )
    }

    func runJobDefinition(id: String, dryRun: Bool = false) async throws -> ActionResponse {
        try await post(
            "/api/jobs/definitions/\(Self.pathEncode(id))/run?dry_run=\(dryRun)"
        )
    }

    func runAllJobDefinitions(dryRun: Bool = false) async throws -> ActionResponse {
        try await post("/api/jobs/definitions/run-all?dry_run=\(dryRun)")
    }

    func runQuickSync(_ request: QuickSyncRequest) async throws -> ActionResponse {
        try await post("/api/jobs/backup/quick", body: request)
    }

    func checkPair(name: String) async throws -> ActionResponse {
        try await post("/api/jobs/backup/check/\(Self.pathEncode(name))")
    }

    func runRestoreTest(pair: String? = nil) async throws -> ActionResponse {
        let query = pair.map { "?pairs=\(Self.queryEncode($0))" } ?? ""
        return try await post("/api/jobs/backup/restore-test\(query)")
    }

    func browseLocal(path: String = "") async throws -> BrowseResponse {
        try await get("/api/browse/local?path=\(Self.queryEncode(path))")
    }

    func getRecoveryStaging() async throws -> RecoveryStagingResponse { try await get("/api/recovery/staging") }

    func downloadRecoveryStagingArchive(recoveryID: String) async throws -> URL {
        try await download(
            "/api/recovery/staging/\(Self.pathEncode(recoveryID))/download",
            filename: "\(recoveryID)-\(UUID().uuidString).zip",
            using: vaultDownloadSession,
            timeout: 960
        )
    }

    func removeRecoveryStaging(id: String, currentPassword: String) async throws -> ActionResponse {
        try await delete("/api/recovery/staging/\(Self.pathEncode(id))", body: ["current_password": currentPassword])
    }

    func removeVaultLocalCopy(uploadID: String, currentPassword: String) async throws -> ActionResponse {
        try await delete("/api/vault/library/\(Self.pathEncode(uploadID))", body: ["current_password": currentPassword])
    }

    func getRemoteProviders() async throws -> RemoteProvidersResponse {
        try await get("/api/remotes/providers")
    }

    func startRemoteSetup(_ request: RemoteSetupStart) async throws -> RemoteSetupSession {
        try await post("/api/remotes/setup", body: request, timeout: 70)
    }

    func startRemoteSetup(name: String, provider: String) async throws -> RemoteSetupSession {
        try await startRemoteSetup(
            RemoteSetupStart(
                name: name,
                provider: provider,
                express: provider == "drive" || provider == "iclouddrive"
            )
        )
    }

    func answerRemoteSetup(id: String, answer: String, step: Int) async throws -> RemoteSetupSession {
        try await post("/api/remotes/setup/\(Self.pathEncode(id))/answer", body: RemoteSetupAnswer(answer: answer, step: step), timeout: 70)
    }

    func saveRemoteSetup(id: String) async throws -> RemoteSetupSaved {
        try await post("/api/remotes/setup/\(Self.pathEncode(id))/save", body: [String: String](), timeout: 70)
    }

    func cancelRemoteSetup(id: String) async throws {
        let _: ActionResponse = try await delete("/api/remotes/setup/\(Self.pathEncode(id))", body: [String: String]())
    }

    func browseRemote(path: String = "") async throws -> BrowseResponse {
        try await get("/api/browse/rclone?path=\(Self.queryEncode(path))")
    }

    func searchBrowse(path: String, query: String, isRemote: Bool) async throws -> BrowseResponse {
        let endpoint = isRemote ? "rclone" : "local"
        return try await get(
            "/api/browse/\(endpoint)?path=\(Self.queryEncode(path))&q=\(Self.queryEncode(query))",
            timeout: 65
        )
    }

    func createDirectory(kind: String, parent: String, name: String) async throws -> CreateDirectoryResponse {
        do {
            return try await post(
                "/api/browse/directory",
                body: CreateDirectoryRequest(kind: kind, parent: parent, name: name)
            )
        } catch APIError.server(let status, let message)
            where Self.isMissingCreateDirectoryEndpoint(status: status, message: message) {
            throw APIError.serverFeatureUnavailable(feature: "Neue Ordner")
        }
    }

    func getAuditEvents(limit: Int = 100) async throws -> AuditResponse {
        try await get("/api/maintenance/audit?limit=\(limit)")
    }

    func getMaintenanceLogs(limit: Int = 200) async throws -> MaintenanceLogsResponse {
        try await get("/api/maintenance/logs?limit=\(limit)")
    }

    func getLockdownStatus() async throws -> LockdownStatusResponse {
        try await get("/api/lockdown")
    }

    func activateLockdown(password: String, reason: String) async throws -> LockdownActivationResponse {
        try await post("/api/lockdown", body: ["password": password, "reason": reason], timeout: 45)
    }

    func releaseLockdown(password: String) async throws -> LockdownReleaseResponse {
        try await post("/api/lockdown/release", body: ["password": password], timeout: 30)
    }

    func getObjectLockReport(refresh: Bool = false) async throws -> ObjectLockReportResponse {
        try await get("/api/storage/object-lock?refresh=\(refresh ? "true" : "false")")
    }

    func getBitrotScrubStatus() async throws -> BitrotScrubStatusResponse {
        try await get("/api/jobs/bitrot-scrub/status")
    }

    func startBitrotScrub(pairs: [String]? = nil) async throws -> ActionResponse {
        try await post("/api/jobs/bitrot-scrub", body: BitrotScrubRunRequest(pairs: pairs), timeout: 30)
    }

    func getBootDrillStatus() async throws -> BootDrillStatusResponse {
        try await get("/api/pbs/boot-drill/status")
    }

    func startBootDrill() async throws -> BootDrillStartResponse {
        try await post("/api/pbs/boot-drill", body: [String: String](), timeout: 30)
    }

    func getPairConflicts(name: String) async throws -> PairConflictsResponse {
        try await get("/api/pairs/\(Self.pathEncode(name))/conflicts")
    }

    func resolvePairConflict(name: String, basePath: String, choice: String, password: String? = nil) async throws -> ConflictResolveResponse {
        try await post(
            "/api/pairs/\(Self.pathEncode(name))/conflicts/resolve",
            body: ConflictResolveRequest(basePath: basePath, choice: choice, password: password),
            timeout: 30
        )
    }

    func getStagingDiff(recoveryID: String, path: String) async throws -> TextDiffResponse {
        try await get("/api/recovery/staging/\(Self.pathEncode(recoveryID))/diff?path=\(Self.queryEncode(path))")
    }

    func getCloudQuota(refresh: Bool = false) async throws -> CloudQuotaResponse {
        try await get("/api/storage/quota?refresh=\(refresh ? "true" : "false")", timeout: 45)
    }

    func getRansomwareStatus() async throws -> RansomwareStatusResponse {
        try await get("/api/security/ransomware-status")
    }

    func initPairCanary(pair: String, filename: String? = nil, currentPassword: String? = nil) async throws -> CanaryInitResponse {
        try await post(
            "/api/security/canary/\(Self.pathEncode(pair))/init",
            body: CanaryInitRequest(filename: filename, currentPassword: currentPassword),
            timeout: 30
        )
    }

    func verifyPairCanary(pairName: String) async throws -> CanaryVerifyResponse {
        try await post(
            "/api/security/canary/\(Self.pathEncode(pairName))/verify",
            body: [String: String](),
            timeout: 30
        )
    }

    func browseTimeTravel(identity: String, pointID: String, path: String = "") async throws -> TimeTravelBrowseResponse {
        let query = "identity=\(Self.queryEncode(identity))&point_id=\(Self.queryEncode(pointID))&path=\(Self.queryEncode(path))"
        return try await get("/api/recovery/timetravel/browse?\(query)")
    }

    func getTimeTravelHistory(identity: String, path: String) async throws -> TimeTravelHistoryResponse {
        let query = "identity=\(Self.queryEncode(identity))&path=\(Self.queryEncode(path))"
        return try await get("/api/recovery/timetravel/history?\(query)")
    }

    func getTimeTravelDiff(identity: String, path: String, fromPoint: String, toPoint: String = "current") async throws -> TextDiffResponse {
        let query = "identity=\(Self.queryEncode(identity))&path=\(Self.queryEncode(path))&from_point=\(Self.queryEncode(fromPoint))&to_point=\(Self.queryEncode(toPoint))"
        return try await get("/api/recovery/timetravel/diff?\(query)")
    }

    func getCryptCandidates() async throws -> CryptCandidatesResponse {
        try await get("/api/remotes/crypt/candidates")
    }

    func createCryptRemote(_ request: CryptCreateRequest) async throws -> CryptCreateResponse {
        try await post("/api/remotes/crypt", body: request, timeout: 45)
    }

    func verifyCryptRemote(name: String) async throws -> CryptVerifyResponse {
        try await post("/api/remotes/crypt/\(Self.pathEncode(name))/verify")
    }

    func previewPairVersions(pair: String) async throws -> VersionsPreviewResponse {
        try await get("/api/jobs/versions/preview?pair=\(Self.queryEncode(pair))", timeout: 60)
    }

    func prunePairVersions(pair: String, password: String) async throws -> VersionsPreviewResponse {
        try await post(
            "/api/jobs/versions/prune",
            body: VersionsPruneRequest(pair: pair, password: password),
            timeout: 120
        )
    }

    func getBandwidthHeatmap(days: Int = 90) async throws -> BandwidthHeatmapResponse {
        try await get("/api/jobs/bandwidth/heatmap?days=\(days)")
    }

    func getBandwidthSuggestions() async throws -> BandwidthSuggestionsResponse {
        try await get("/api/jobs/bandwidth/suggestions")
    }

    func getDatabaseStatus() async throws -> DatabaseStatus {
        try await get("/api/maintenance/database")
    }

    func pruneDatabase(days: Int, keepLatest: Int) async throws -> DatabasePruneResponse {
        try await post("/api/maintenance/database/prune?days=\(days)&keep_latest=\(keepLatest)")
    }

    func getConfigSnapshots() async throws -> SnapshotListResponse {
        try await get("/api/maintenance/config/snapshots")
    }

    func createConfigSnapshot() async throws -> SnapshotCreateResponse {
        try await post("/api/maintenance/config/snapshots")
    }

    func restoreConfigSnapshot(_ request: SnapshotRestoreRequest) async throws -> SnapshotRestoreResponse {
        try await post("/api/maintenance/config/snapshots/restore", body: request)
    }

    func getFilterFile() async throws -> FilterFile {
        try await get("/api/config/filter-file")
    }

    func saveFilterFile(_ request: FilterFileSaveRequest) async throws -> FilterFileSaveResponse {
        try await put("/api/config/filter-file", body: request)
    }

    func changePassword(current: String, new: String) async throws -> PasswordChangeResponse {
        try await post(
            "/api/config/change-password",
            body: PasswordChangeRequest(currentPassword: current, newPassword: new)
        )
    }

    func downloadSupportBundle() async throws -> URL {
        try await download(
            "/api/maintenance/support-bundle",
            filename: "sicherpfad-support-\(UUID().uuidString).zip"
        )
    }

    func getJobs(limit: Int = 50) async throws -> JobSearchResponse {
        try await get("/api/jobs/search?limit=\(limit)")
    }

    func searchJobs(
        kind: String?, status: String?, query: String, limit: Int = 50, offset: Int = 0
    ) async throws -> JobSearchResponse {
        var parameters = ["limit=\(limit)", "offset=\(offset)"]
        if let kind, !kind.isEmpty { parameters.append("kind=\(Self.queryEncode(kind))") }
        if let status, !status.isEmpty { parameters.append("status=\(Self.queryEncode(status))") }
        if !query.isEmpty { parameters.append("q=\(Self.queryEncode(query))") }
        return try await get("/api/jobs/search?\(parameters.joined(separator: "&"))")
    }

    func downloadJobsCSV(kind: String?, status: String?, query: String) async throws -> URL {
        var parameters = ["limit=10000"]
        if let kind, !kind.isEmpty { parameters.append("kind=\(Self.queryEncode(kind))") }
        if let status, !status.isEmpty { parameters.append("status=\(Self.queryEncode(status))") }
        if !query.isEmpty { parameters.append("q=\(Self.queryEncode(query))") }
        return try await download(
            "/api/jobs/export.csv?\(parameters.joined(separator: "&"))",
            filename: "sicherpfad-jobs-\(UUID().uuidString).csv"
        )
    }

    func getJob(id: Int) async throws -> JobRecord {
        try await get("/api/jobs/\(id)")
    }

    func getJobLog(id: Int) async throws -> JobLogResponse {
        try await get("/api/jobs/\(id)/log?tail=600")
    }

    func downloadJobLog(id: Int) async throws -> URL {
        try await download(
            "/api/jobs/\(id)/log/download",
            filename: "sicherpfad-job-\(id)-\(UUID().uuidString).log"
        )
    }

    func retryJob(id: Int, dryRun: Bool = false) async throws -> ActionResponse {
        try await post("/api/jobs/\(id)/retry?dry_run=\(dryRun)")
    }

    func retryFailedJobPaths(id: Int, dryRun: Bool) async throws -> ActionResponse {
        try await post("/api/jobs/\(id)/retry?dry_run=\(dryRun)&failed_only=true")
    }

    func getDoctor() async throws -> DoctorResponse {
        try await get("/api/diagnostics/doctor")
    }

    func getProgress() async throws -> BackupProgress {
        try await get("/api/jobs/backup/progress")
    }

    func streamProgress(
        onUpdate: @escaping (BackupProgress) async -> Void
    ) async throws {
        var request = URLRequest(url: try url(for: "/api/jobs/progress/stream"))
        request.httpMethod = "GET"
        request.setValue("text/event-stream", forHTTPHeaderField: "Accept")
        request.timeoutInterval = 90
        try originPolicy.validateRequest(request)
        let (bytes, response) = try await session.bytes(for: request, delegate: originPolicy)
        try originPolicy.validateResponse(response)
        guard let http = response as? HTTPURLResponse else { throw APIError.invalidResponse }
        if http.statusCode == 401 { clearLocalSession(); throw APIError.unauthenticated }
        guard (200..<300).contains(http.statusCode) else {
            throw APIError.server(status: http.statusCode, message: "HTTP \(http.statusCode)")
        }
        persistSession()
        for try await line in bytes.lines {
            try Task.checkCancellation()
            guard line.hasPrefix("data:") else { continue }
            let rawPayload = String(line.dropFirst(5)).trimmingCharacters(in: .whitespaces)
            guard !rawPayload.isEmpty, let payloadData = rawPayload.data(using: .utf8) else { continue }
            if let decoded = try? decoder.decode(BackupProgress.self, from: payloadData) {
                await onUpdate(decoded)
            }
        }
    }

    func getPBSStatus() async throws -> PBSStatus {
        try await get("/api/pbs/status")
    }

    func runBackup(pair: String? = nil, dryRun: Bool = false) async throws -> ActionResponse {
        if let pair {
            return try await post("/api/jobs/backup/run-pair/\(Self.pathEncode(pair))?dry_run=\(dryRun)")
        }
        return try await post("/api/jobs/backup/run?dry_run=\(dryRun)")
    }

    func startCloudTransfer(source: String, destination: String) async throws -> ActionResponse {
        try await post("/api/cloud-transfer", body: ["source": source, "destination": destination])
    }

    func cancelBackup() async throws -> ActionResponse {
        try await post("/api/jobs/backup/cancel")
    }

    func runPBS(target: String?) async throws -> ActionResponse {
        try await post("/api/pbs/run", body: PBSRunRequest(target: target))
    }

    func cancelPBS() async throws -> ActionResponse {
        try await post("/api/pbs/cancel")
    }

    func pauseScheduler(minutes: Int) async throws -> SchedulerControl {
        try await post("/api/jobs/scheduler/pause", body: SchedulerPauseRequest(minutes: minutes))
    }

    func resumeScheduler() async throws -> SchedulerControl {
        try await post("/api/jobs/scheduler/resume")
    }

    func getSessions() async throws -> DeviceSessionsResponse {
        try await get("/api/sessions")
    }

    func revokeSession(sid: String) async throws -> SessionRevokeResponse {
        var request = URLRequest(url: try url(for: "/api/sessions/\(sid)"))
        request.httpMethod = "DELETE"
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue(origin, forHTTPHeaderField: "Origin")
        try addCSRF(to: &request)
        let (data, response) = try await performDataRequest(request)
        try validate(response, data: data, allowed: 200..<300)
        return try decoder.decode(SessionRevokeResponse.self, from: data)
    }

    func revokeOtherSessions() async throws -> SessionRevokeOthersResponse {
        try await post("/api/sessions/revoke-others")
    }

    func logout() async throws -> LogoutResult {
        defer { clearLocalSession() }
        var request = URLRequest(url: try url(for: "/logout"))
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue(origin, forHTTPHeaderField: "Origin")
        request.timeoutInterval = 4
        try addCSRF(to: &request)
        let (data, response) = try await performDataRequest(request, using: lifecycleSession)
        guard let http = response as? HTTPURLResponse else { throw APIError.invalidResponse }
        if (200..<400).contains(http.statusCode) {
            return LogoutResult(
                globalRevocation: true,
                localSessionCleared: true,
                detail: nil
            )
        }
        if let partial = try? decoder.decode(LogoutResult.self, from: data),
           partial.localSessionCleared {
            return partial
        }
        try validate(response, data: data, allowed: 200..<400)
        throw APIError.invalidResponse
    }

    func clearLocalSession() {
        persistenceLock.lock()
        defer { persistenceLock.unlock() }
        exportGeneration += 1
        for directory in exportDirectories { try? FileManager.default.removeItem(at: directory) }
        exportDirectories.removeAll()
        remembersSession = false
        clearCookies()
    }

    func setSessionPersistence(_ enabled: Bool) {
        persistenceLock.lock()
        defer { persistenceLock.unlock() }
        remembersSession = enabled
        if enabled { persistSession() } else { removeOwnedPersistentSession() }
    }

    func deferSessionPersistenceUntilAccepted() {
        persistenceLock.lock()
        defer { persistenceLock.unlock() }
        remembersSession = false
    }

    private func persistSession() {
        persistenceLock.lock()
        defer { persistenceLock.unlock() }
        guard baseURL.scheme?.lowercased() == "https" else {
            sessionPersistence?.remove(for: baseURL)
            return
        }
        guard remembersSession else { return }
        let names = Set([Self.sessionCookie, Self.csrfCookie])
        let cookies = (cookieStorage.cookies(for: baseURL) ?? []).filter { names.contains($0.name) }
        guard let value = cookies.first(where: { $0.name == Self.sessionCookie })?.value, !value.isEmpty else { return }
        if sessionPersistence?.save(cookies, for: baseURL, replacingSession: persistedSessionValue) == true {
            persistedSessionValue = value
        }
    }

    private func get<T: Decodable>(_ path: String, timeout: TimeInterval? = nil) async throws -> T {
        var request = URLRequest(url: try url(for: path))
        request.httpMethod = "GET"
        if let timeout { request.timeoutInterval = timeout }
        return try await send(request)
    }

    private func post<T: Decodable>(_ path: String) async throws -> T {
        var request = URLRequest(url: try url(for: path))
        request.httpMethod = "POST"
        request.setValue(origin, forHTTPHeaderField: "Origin")
        try addCSRF(to: &request)
        return try await send(request)
    }

    private func post<Body: Encodable, T: Decodable>(
        _ path: String,
        body: Body,
        using requestSession: URLSession? = nil,
        timeout: TimeInterval? = nil
    ) async throws -> T {
        var request = URLRequest(url: try url(for: path))
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue(origin, forHTTPHeaderField: "Origin")
        try addCSRF(to: &request)
        request.httpBody = try JSONEncoder().encode(body)
        if let timeout { request.timeoutInterval = timeout }
        return try await send(request, using: requestSession ?? session)
    }

    private var exportDirectories: Set<URL> = []
    private var exportGeneration = 0

    private func exportEpoch() -> Int {
        persistenceLock.lock()
        defer { persistenceLock.unlock() }
        return exportGeneration
    }

    private func writeOwnedExport(filename: String, epoch: Int, write: (URL) throws -> Void) throws -> URL {
        persistenceLock.lock()
        defer { persistenceLock.unlock() }
        guard epoch == exportGeneration else { throw APIError.unauthenticated }
        let result = try Self.writeExport(filename: filename, write: write)
        exportDirectories.insert(result.deletingLastPathComponent())
        return result
    }

    private func download(_ path: String, filename: String, using requestSession: URLSession? = nil, timeout: TimeInterval? = nil) async throws -> URL {
        let epoch = exportEpoch()
        var request = URLRequest(url: try url(for: path))
        request.httpMethod = "GET"
        if let timeout { request.timeoutInterval = timeout }
        let (temporary, response) = try await performDownloadRequest(request, using: requestSession ?? session)
        defer { try? FileManager.default.removeItem(at: temporary) }
        guard let http = response as? HTTPURLResponse else { throw APIError.invalidResponse }
        if http.statusCode == 401 { clearLocalSession(); throw APIError.unauthenticated }
        if !(200..<300).contains(http.statusCode) {
            let errorData = (try? Data(contentsOf: temporary)) ?? Data()
            try validate(response, data: errorData, allowed: 200..<300)
        }
        return try writeOwnedExport(filename: filename, epoch: epoch) { target in
            try FileManager.default.moveItem(at: temporary, to: target)
        }
    }

    private func postDownload<Body: Encodable>(
        _ path: String,
        body: Body,
        filename: String
    ) async throws -> URL {
        let epoch = exportEpoch()
        var request = URLRequest(url: try url(for: path))
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue(origin, forHTTPHeaderField: "Origin")
        try addCSRF(to: &request)
        request.httpBody = try JSONEncoder().encode(body)
        let (data, response) = try await performDataRequest(request)
        try validate(response, data: data, allowed: 200..<300)
        return try writeOwnedExport(filename: filename, epoch: epoch) { target in
            try data.write(to: target, options: [.atomic, .completeFileProtection])
        }
    }

    static func sanitizedExportFilename(_ filename: String) -> String {
        let forbidden = CharacterSet(charactersIn: "/\\:").union(.controlCharacters)
        let sanitized = filename.components(separatedBy: forbidden)
            .joined(separator: "_")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        // Bound the UTF-8 length, including multi-byte filenames, below NAME_MAX.
        let bounded = String(decoding: sanitized.utf8.prefix(180), as: UTF8.self)
        return bounded.isEmpty || bounded == "." || bounded == ".." ? "download" : bounded
    }

    static func writeExport(
        filename: String,
        fileManager files: FileManager = .default,
        write: (URL) throws -> Void
    ) throws -> URL {
        let directory = files.temporaryDirectory.appendingPathComponent(
            "sicherpfad-export-\(UUID().uuidString)", isDirectory: true
        )
        try files.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [
            .posixPermissions: 0o700,
            .protectionKey: FileProtectionType.complete
        ])
        do {
            let target = directory.appendingPathComponent(sanitizedExportFilename(filename), isDirectory: false)
            try write(target)
            try files.setAttributes([
                .posixPermissions: 0o600,
                .protectionKey: FileProtectionType.complete
            ], ofItemAtPath: target.path)
            var excludedValues = URLResourceValues()
            excludedValues.isExcludedFromBackup = true
            var excludedDir = directory
            try excludedDir.setResourceValues(excludedValues)
            var excludedTarget = target
            try excludedTarget.setResourceValues(excludedValues)
            return target
        } catch {
            try? files.removeItem(at: directory)
            throw error
        }
    }

    private func put<Body: Encodable, T: Decodable>(_ path: String, body: Body) async throws -> T {
        var request = URLRequest(url: try url(for: path))
        request.httpMethod = "PUT"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue(origin, forHTTPHeaderField: "Origin")
        try addCSRF(to: &request)
        request.httpBody = try JSONEncoder().encode(body)
        return try await send(request)
    }

    private func delete<Body: Encodable, T: Decodable>(
        _ path: String,
        body: Body,
        using requestSession: URLSession? = nil,
        timeout: TimeInterval? = nil
    ) async throws -> T {
        var request = URLRequest(url: try url(for: path))
        request.httpMethod = "DELETE"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue(origin, forHTTPHeaderField: "Origin")
        try addCSRF(to: &request)
        request.httpBody = try JSONEncoder().encode(body)
        if let timeout { request.timeoutInterval = timeout }
        return try await send(request, using: requestSession ?? session)
    }

    private func send<T: Decodable>(
        _ request: URLRequest,
        using requestSession: URLSession? = nil
    ) async throws -> T {
        let (data, response) = try await performDataRequest(request, using: requestSession ?? session)
        guard let http = response as? HTTPURLResponse else { throw APIError.invalidResponse }
        if http.statusCode == 401 { clearLocalSession(); throw APIError.unauthenticated }
        if !(200..<300).contains(http.statusCode) {
            if let structured = Self.structuredError(
                status: http.statusCode,
                path: request.url?.path ?? "",
                data: data
            ) {
                throw structured
            }
            throw APIError.server(status: http.statusCode, message: Self.errorMessage(data) ?? "Serverfehler (HTTP \(http.statusCode))")
        }
        do {
            let decoded = try decoder.decode(T.self, from: data)
            persistSession()
            return decoded
        } catch {
            throw APIError.incompatibleResponse(
                resource: Self.responseResource(for: request.url?.path ?? "")
            )
        }
    }

    private func addCSRF(to request: inout URLRequest) throws {
        guard let token = cookie(named: Self.csrfCookie)?.value else { throw APIError.missingCSRF }
        request.setValue(token, forHTTPHeaderField: "X-CSRF-Token")
    }

    private func cookie(named name: String) -> HTTPCookie? {
        cookieStorage.cookies(for: baseURL)?.first { $0.name == name }
    }

    private func sendLogin<T: Decodable>(_ request: URLRequest) async throws -> T {
        let (data, response) = try await performDataRequest(request, using: loginSession)
        guard let http = response as? HTTPURLResponse else { throw APIError.invalidResponse }
        guard (200..<300).contains(http.statusCode) else {
            throw APIError.server(
                status: http.statusCode,
                message: Self.loginServerMessage(status: http.statusCode)
            )
        }
        do {
            return try decoder.decode(T.self, from: data)
        } catch {
            throw APIError.incompatibleResponse(resource: "Anmeldung")
        }
    }

    private static func loginServerMessage(status: Int) -> String {
        switch status {
        case 404, 405:
            "Diese Serverversion unterstützt die native Anmeldung nicht. Die App versucht den kompatiblen Anmeldeweg."
        case 500..<600:
            "Der Server konnte die Anmeldung gerade nicht verarbeiten. Versuche es später erneut oder prüfe den Serverstatus."
        default:
            "Die Anmeldung wurde vom Server abgelehnt. Prüfe Adresse und Zugangsdaten und versuche es erneut."
        }
    }

    private func clearCookies() {
        persistenceLock.lock()
        defer { persistenceLock.unlock() }
        removeOwnedPersistentSession()
        let appCookieNames = Set([Self.sessionCookie, Self.csrfCookie])
        cookieStorage.cookies(for: baseURL)?
            .filter { appCookieNames.contains($0.name) }
            .forEach(cookieStorage.deleteCookie)
    }

    private func removeOwnedPersistentSession() {
        if let value = persistedSessionValue {
            sessionPersistence?.remove(for: baseURL, matchingSession: value)
        }
        persistedSessionValue = nil
    }

    private var origin: String {
        var components = URLComponents(url: baseURL, resolvingAgainstBaseURL: false)
        components?.path = ""
        components?.query = nil
        components?.fragment = nil
        return components?.string?.trimmingCharacters(in: CharacterSet(charactersIn: "/")) ?? baseURL.absoluteString
    }

    private func url(for path: String) throws -> URL {
        let prefix = baseURL.absoluteString.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        let combined = prefix + (path.hasPrefix("/") ? path : "/" + path)
        guard let candidate = URL(string: combined), originPolicy.allows(candidate) else {
            throw APIError.invalidServer
        }
        return candidate
    }

    private func performDataRequest(
        _ request: URLRequest,
        using requestSession: URLSession? = nil
    ) async throws -> (Data, URLResponse) {
        try originPolicy.validateRequest(request)
        let result = try await (requestSession ?? session).data(for: request, delegate: originPolicy)
        try originPolicy.validateResponse(result.1)
        return result
    }

    private func performDownloadRequest(
        _ request: URLRequest,
        using requestSession: URLSession
    ) async throws -> (URL, URLResponse) {
        try originPolicy.validateRequest(request)
        let result = try await requestSession.download(for: request, delegate: originPolicy)
        do {
            try originPolicy.validateResponse(result.1)
            return result
        } catch {
            try? FileManager.default.removeItem(at: result.0)
            throw error
        }
    }

    private func validate(_ response: URLResponse, data: Data, allowed: Range<Int>) throws {
        guard let http = response as? HTTPURLResponse else { throw APIError.invalidResponse }
        guard allowed.contains(http.statusCode) else {
            throw APIError.server(status: http.statusCode, message: Self.errorMessage(data) ?? "HTTP \(http.statusCode)")
        }
    }

    private static func pathEncode(_ value: String) -> String {
        if value == "." { return "%2E" }
        if value == ".." { return "%2E%2E" }
        return value.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed.subtracting(CharacterSet(charactersIn: "/?#"))) ?? value
    }

    private static func errorMessage(_ data: Data) -> String? {
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let detail = object["detail"] else { return nil }
        if let text = detail as? String { return text }
        if let dictionary = detail as? [String: Any], let message = dictionary["message"] as? String { return message }
        return nil
    }

    private static func isMissingCreateDirectoryEndpoint(status: Int, message: String) -> Bool {
        if status == 405 { return true }
        guard status == 404 else { return false }
        return Set([
            "not found",
            "http 404",
            "serverfehler (http 404)"
        ]).contains(message.trimmingCharacters(in: .whitespacesAndNewlines).lowercased())
    }

    private static func responseResource(for path: String) -> String {
        switch true {
        case path.hasSuffix("/api/storage/overview"):
            "Dateizahlen und Größen"
        case path.hasSuffix("/api/diagnostics/overview"):
            "Lagebild"
        case path.hasSuffix("/api/config"):
            "Konfiguration"
        case path.hasSuffix("/api/jobs/search") || path.hasSuffix("/api/jobs/list"):
            "Laufhistorie"
        case path.hasSuffix("/api/jobs/backup/progress"):
            "Laufstatus"
        case path.hasSuffix("/api/pbs/status"):
            "PBS-Status"
        default:
            "Serverdaten"
        }
    }

    private static func queryEncode(_ value: String) -> String {
        value.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed.subtracting(CharacterSet(charactersIn: "&=+?#"))) ?? value
    }

    private static func formEncode(_ value: String) -> String {
        let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-._~"))
        return value.addingPercentEncoding(withAllowedCharacters: allowed) ?? value
    }

    private static func loginCSRFToken(from data: Data) -> String? {
        guard let html = String(data: data, encoding: .utf8),
              let expression = try? NSRegularExpression(
                  pattern: #"name=["']login_csrf["'][^>]*value=["']([^"']+)["']"#,
                  options: [.caseInsensitive]
              ),
              let match = expression.firstMatch(
                  in: html,
                  range: NSRange(html.startIndex..<html.endIndex, in: html)
              ),
              let tokenRange = Range(match.range(at: 1), in: html) else {
            return nil
        }
        let token = String(html[tokenRange])
        return token.count >= 20 ? token : nil
    }

    private static func structuredError(status: Int, path: String, data: Data) -> APIError? {
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        let detail = object["detail"] as? [String: Any]
        let plainDetail = object["detail"] as? String
        let validationDetails = object["detail"] as? [[String: Any]]
        if status == 422, let validationDetails {
            let errors = validationDetails.compactMap { $0["msg"] as? String }
            return .configValidation(errors: errors.isEmpty ? ["Eingaben sind ungültig."] : errors)
        }
        let message = detail?["message"] as? String ?? plainDetail ?? "Anfrage konnte nicht abgeschlossen werden."
        let currentRevision = detail?["current_revision"] as? String
        if status == 403, path.hasSuffix("/change-password") || path.hasSuffix("/snapshots/restore") || path.hasSuffix("/versions/prune") {
            return .reauthenticationRequired(message: message)
        }
        if status == 409, path.hasSuffix("/filter-file") || path.hasSuffix("/snapshots/restore") {
            return .revisionConflict(message: message, currentRevision: currentRevision)
        }
        guard let detail else { return nil }
        if status == 409, detail["reload_required"] as? Bool == true {
            return .configConflict(message: message, currentRevision: currentRevision)
        }
        if status == 428, detail["reload_required"] as? Bool == true {
            return .configRevisionRequired(message: message, currentRevision: currentRevision)
        }
        if status == 403, detail["reauth_required"] as? Bool == true {
            return .configReauthenticationRequired(message: message)
        }
        if status == 422 {
            return .configValidation(errors: detail["errors"] as? [String] ?? [message])
        }
        return nil
    }
}
