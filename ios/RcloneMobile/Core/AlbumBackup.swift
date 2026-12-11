import Combine
import CryptoKit
import Foundation
import Photos

struct AlbumBackupPlan: Codable, Equatable {
    let albumID: String
    let title: String
    let scope: VaultQueueScope
    let enrollmentID: UUID
}

struct AlbumBackupChoice: Identifiable {
    let id: String
    let title: String
}

@MainActor
final class AlbumBackupModel: ObservableObject {
    @Published private(set) var plans: [String: AlbumBackupPlan]
    @Published private(set) var messages: [String: String] = [:]
    private let defaults: UserDefaults
    private let root: URL
    private static let plansKey = "sicherpfadAlbumBackupPlans"
    private var running = false

    init(defaults: UserDefaults = .standard, root: URL? = nil) {
        self.defaults = defaults
        self.root = root ?? VaultQueueStore().root.deletingLastPathComponent()
            .appendingPathComponent("AlbumBackup", isDirectory: true)
        plans = defaults.data(forKey: Self.plansKey)
            .flatMap { try? JSONDecoder().decode([String: AlbumBackupPlan].self, from: $0) } ?? [:]
    }

    static func accountKey(for model: AppModel) -> String? {
        guard model.phase == .signedIn, !model.isDemoMode,
              let server = try? APIClient.normalizedServerURL(model.serverAddress) else { return nil }
        return VaultQueueScope(serverURL: server, username: model.savedUsername,
                               pairID: "", source: "", target: "", direction: "").accountKey
    }

    func activePlan(for model: AppModel) -> AlbumBackupPlan? {
        guard let key = Self.accountKey(for: model), let plan = plans[key],
              let pair = model.config?.backup.pairs.first(where: { $0.enabled && $0.id == plan.scope.pairID }),
              pair.local == plan.scope.source, pair.remote == plan.scope.target,
              pair.direction == plan.scope.direction else { return nil }
        return plan
    }

    func enroll(_ album: AlbumBackupChoice, scope: VaultQueueScope) {
        if let existing = plans[scope.accountKey], existing.albumID == album.id, existing.scope == scope {
            return
        }
        let enrollmentID = Self.stableID([scope.key, album.id])
        plans[scope.accountKey] = AlbumBackupPlan(albumID: album.id, title: album.title, scope: scope,
                                                 enrollmentID: enrollmentID)
        messages[scope.accountKey] = nil
        savePlans()
    }

    func stop(accountKey: String) {
        plans[accountKey] = nil
        messages[accountKey] = nil
        savePlans()
    }

    private func savePlans() {
        defaults.set(try? JSONEncoder().encode(plans), forKey: Self.plansKey)
    }

    static func albumChoices() async -> [AlbumBackupChoice]? {
        var access = PHPhotoLibrary.authorizationStatus(for: .readWrite)
        if access == .notDetermined { access = await PHPhotoLibrary.requestAuthorization(for: .readWrite) }
        guard access == .authorized else { return nil }
        let albums = PHAssetCollection.fetchAssetCollections(with: .album, subtype: .any, options: nil)
        return (0..<albums.count).compactMap { index in
            let item = albums.object(at: index)
            guard let title = item.localizedTitle else { return nil }
            return AlbumBackupChoice(id: item.localIdentifier, title: title)
        }.sorted { $0.title.localizedStandardCompare($1.title) == .orderedAscending }
    }

    func run(_ plan: AlbumBackupPlan, model: AppModel) async {
        do {
            // A foreground or account change cancels the previous request. Let its
            // PhotoKit operation and queue cleanup finish before opening the ledger.
            while running { try await Task.sleep(for: .milliseconds(100)) }
            try Task.checkCancellation()
            guard activePlan(for: model) == plan else { return }
            running = true
            defer { running = false }
            let accountKey = plan.scope.accountKey
            guard PHPhotoLibrary.authorizationStatus(for: .readWrite) == .authorized else {
                messages[accountKey] = "Die Album-Sicherung braucht in den iOS-Einstellungen vollen Fotozugriff."
                return
            }
            let albums = PHAssetCollection.fetchAssetCollections(withLocalIdentifiers: [plan.albumID], options: nil)
            guard let album = albums.firstObject else {
                messages[accountKey] = "Das ausgewählte Album ist nicht mehr verfügbar."
                return
            }
            messages[accountKey] = "Album wird geprüft …"
            try await model.withCurrentClient { client in
                try await sync(album, plan: plan, client: client) {
                    guard let liveClient = model.client, liveClient === client else { return false }
                    return self.activePlan(for: model) == plan
                        && PHPhotoLibrary.authorizationStatus(for: .readWrite) == .authorized
                }
            }
        } catch is CancellationError {
            if !Task.isCancelled, activePlan(for: model) == plan {
                messages[plan.scope.accountKey] = nil
            }
        } catch {
            guard !Task.isCancelled, activePlan(for: model) == plan else { return }
            messages[plan.scope.accountKey] = "Album-Sicherung unterbrochen. \(error.localizedDescription)"
        }
    }

    private func sync(_ album: PHAssetCollection, plan: AlbumBackupPlan, client: any APIClientProtocol,
                      isCurrent: () -> Bool) async throws {
        let directory = root.appendingPathComponent(plan.enrollmentID.uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true,
                                                  attributes: [.protectionKey: FileProtectionType.complete])
        var excludedDirectory = directory
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try excludedDirectory.setResourceValues(values)

        let incoming = directory.appendingPathComponent("Incoming", isDirectory: true)
        if FileManager.default.fileExists(atPath: incoming.path) {
            try FileManager.default.removeItem(at: incoming)
        }
        let scope = plan.scope
        let store = VaultQueueStore(root: directory.appendingPathComponent("Queue", isDirectory: true))
        let transfer = VaultTransferModel(queueStore: store, showsLiveActivity: false)
        let ledger = try AlbumBackupLedger(url: directory.appendingPathComponent("verified"))
        let accountKey = scope.accountKey
        var verified = 0
        let record: (VaultQueueEntry) throws -> Void = { entry in
            if try ledger.insert(entry.id) { verified += 1 }
        }
        func checkCurrent() throws {
            try Task.checkCancellation()
            guard isCurrent() else { throw CancellationError() }
        }
        func drainQueue() async throws {
            try checkCurrent()
            await transfer.resumeQueue(scope: scope, using: client, onVerified: record,
                                       refreshAfterTransfer: false, isCurrentScope: isCurrent)
            try checkCurrent()
            if let failure = transfer.errorMessage { throw AlbumBackupError.transfer(failure) }
        }

        if !(try store.entries(for: scope)).isEmpty {
            try await drainQueue()
        }
        let assets = PHAsset.fetchAssets(in: album, options: nil)
        var unavailable = 0
        for index in 0..<assets.count {
            if index.isMultiple(of: 32) { await Task.yield() }
            try checkCurrent()
            let asset = assets.object(at: index)
            guard asset.mediaType == .image || asset.mediaType == .video else { continue }
            let resources = PHAssetResource.assetResources(for: asset).filter {
                [.photo, .video, .pairedVideo, .alternatePhoto].contains($0.type)
            }
            if resources.isEmpty { unavailable += 1 }
            for (resourceIndex, resource) in resources.enumerated() {
                try checkCurrent()
                let id = Self.stableID([asset.localIdentifier, "\(resource.type.rawValue)",
                                        resource.originalFilename, "\(resourceIndex)"])
                guard !ledger.contains(id) else { continue }
                messages[accountKey] = "Album wird gesichert … \(verified) Dateien geprüft."
                do {
                    try await stage(resource, id: id, scope: scope, incoming: incoming, transfer: transfer, isCurrent: isCurrent)
                } catch AlbumBackupError.unavailableOriginal {
                    unavailable += 1
                    continue
                }
                try await drainQueue()
            }
        }
        let detail = verified == 0 ? "Keine neuen Dateien." : "\(verified) neue Dateien gesichert und geprüft."
        messages[accountKey] = unavailable == 0 ? detail
            : "\(detail) \(unavailable) Originale waren nicht lesbar und werden beim nächsten Öffnen erneut versucht."
    }

    private func stage(_ resource: PHAssetResource, id: UUID, scope: VaultQueueScope, incoming: URL,
                       transfer: VaultTransferModel, isCurrent: () -> Bool) async throws {
        try FileManager.default.createDirectory(at: incoming, withIntermediateDirectories: false,
                                                  attributes: [.protectionKey: FileProtectionType.complete])
        defer { try? FileManager.default.removeItem(at: incoming) }
        let url = incoming.appendingPathComponent("original")
        let options = PHAssetResourceRequestOptions()
        options.isNetworkAccessAllowed = true
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            PHAssetResourceManager.default().writeData(for: resource, toFile: url, options: options) { error in
                if let error {
                    if (error as NSError).domain == NSCocoaErrorDomain {
                        continuation.resume(throwing: error)
                    } else {
                        continuation.resume(throwing: AlbumBackupError.unavailableOriginal)
                    }
                } else {
                    continuation.resume()
                }
            }
        }
        try Task.checkCancellation()
        guard isCurrent() else { throw CancellationError() }
        try FileManager.default.setAttributes([.protectionKey: FileProtectionType.complete], ofItemAtPath: url.path)
        let size = try url.resourceValues(forKeys: [.fileSizeKey]).fileSize ?? 0
        guard size > 0, Int64(size) <= 50 * 1024 * 1024 * 1024 else {
            throw AlbumBackupError.unavailableOriginal
        }
        let basename = URL(fileURLWithPath: resource.originalFilename).lastPathComponent
        let filename = String(basename.filter { !$0.isNewline && $0 != "\0" }.prefix(200))
        try await transfer.enqueue(fileURL: url, filename: filename.isEmpty ? "Original-\(id)" : filename,
                                   sourceType: "photo", scope: scope, id: id)
    }

    private static func stableID(_ components: [String]) -> UUID {
        let data = (try? JSONEncoder().encode(components)) ?? Data()
        let bytes = Array(SHA256.hash(data: data).prefix(16))
        return UUID(uuid: (bytes[0], bytes[1], bytes[2], bytes[3], bytes[4], bytes[5],
                           bytes[6], bytes[7], bytes[8], bytes[9], bytes[10], bytes[11],
                           bytes[12], bytes[13], bytes[14], bytes[15]))
    }
}

private enum AlbumBackupError: LocalizedError {
    case transfer(String)
    case unavailableOriginal

    var errorDescription: String? {
        switch self {
        case .transfer(let message): message
        case .unavailableOriginal: "Ein Original ist nicht verfügbar."
        }
    }
}

// Record a verified upload before its queue entry is deleted. An interrupted
// record is ignored on the next run, and the queue can re-check the upload.
private final class AlbumBackupLedger {
    private let url: URL
    private var ids: Set<UUID>

    init(url: URL) throws {
        self.url = url
        if FileManager.default.fileExists(atPath: url.path) {
            let journal = String(decoding: try Data(contentsOf: url), as: UTF8.self)
            ids = Set(journal.split(separator: "\n").compactMap { UUID(uuidString: String($0)) })
        } else {
            try Data().write(to: url, options: [.atomic, .completeFileProtection])
            ids = []
        }
    }

    func contains(_ id: UUID) -> Bool { ids.contains(id) }

    func insert(_ id: UUID) throws -> Bool {
        guard !contains(id) else { return false }
        let file = try FileHandle(forWritingTo: url)
        defer { try? file.close() }
        try file.seekToEnd()
        try file.write(contentsOf: Data("\n\(id.uuidString)\n".utf8))
        try file.synchronize()
        ids.insert(id)
        return true
    }
}
