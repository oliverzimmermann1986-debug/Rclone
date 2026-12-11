import CryptoKit
import FileProvider
import Foundation
import UniformTypeIdentifiers

final class VaultFileProvider: NSObject, NSFileProviderReplicatedExtension {
    private let domain: NSFileProviderDomain
    private let snapshots = VaultFilesSnapshots()

    required init(domain: NSFileProviderDomain) {
        self.domain = domain
        super.init()
    }

    func invalidate() {}

    private func authenticatedClient() throws -> VaultFilesHTTP {
        guard let credential = VaultFilesKeychain.load(), !credential.isExpired,
              credential.domainID == domain.identifier.rawValue else {
            throw vaultFilesError(.notAuthenticated)
        }
        return VaultFilesHTTP(credential: credential)
    }

    func item(
        for identifier: NSFileProviderItemIdentifier, request: NSFileProviderRequest,
        completionHandler: @escaping (NSFileProviderItem?, Error?) -> Void
    ) -> Progress {
        let progress = Progress(totalUnitCount: 1)
        let task = Task {
            do {
                let client = try authenticatedClient()
                let record: VaultFilesEntry? = identifier == .rootContainer
                    ? nil : try await client.item(id: identifier.rawValue)
                try Task.checkCancellation()
                _ = try authenticatedClient()
                let item = VaultFilesItem(record: record)
                progress.completedUnitCount = 1
                completionHandler(item, nil)
            } catch {
                completionHandler(nil, error)
            }
        }
        progress.cancellationHandler = { task.cancel() }
        return progress
    }

    func fetchContents(
        for identifier: NSFileProviderItemIdentifier, version requestedVersion: NSFileProviderItemVersion?,
        request: NSFileProviderRequest, completionHandler: @escaping (URL?, NSFileProviderItem?, Error?) -> Void
    ) -> Progress {
        let progress = Progress(totalUnitCount: 1)
        let task = Task {
            do {
                let client = try authenticatedClient()
                let record = try await client.item(id: identifier.rawValue)
                guard record.id == identifier.rawValue else { throw vaultFilesError(.noSuchItem) }
                let item = VaultFilesItem(record: record)
                // iOS currently passes nil here, but never substitute a newer version if that changes.
                // versionNoLongerAvailable is macOS-only; noSuchItem would delete a live file.
                if let requestedVersion, requestedVersion.contentVersion != item.itemVersion.contentVersion {
                    throw NSError(
                        domain: NSCocoaErrorDomain,
                        code: CocoaError.Code.fileReadUnknown.rawValue,
                        userInfo: [NSLocalizedDescriptionKey: "Die angeforderte Dateiversion ist nicht mehr verfügbar."]
                    )
                }
                let downloaded = try await client.download(id: record.id)
                defer { try? FileManager.default.removeItem(at: downloaded) }
                try verify(downloaded, equals: record)
                try Task.checkCancellation()
                _ = try authenticatedClient()
                guard let manager = NSFileProviderManager(for: domain) else {
                    throw vaultFilesError(.serverUnreachable)
                }
                let result = try manager.temporaryDirectoryURL().appendingPathComponent(UUID().uuidString)
                do {
                    try FileManager.default.moveItem(at: downloaded, to: result)
                    try FileManager.default.setAttributes([.protectionKey: FileProtectionType.complete], ofItemAtPath: result.path)
                } catch {
                    try? FileManager.default.removeItem(at: result)
                    throw error
                }
                progress.completedUnitCount = 1
                completionHandler(result, item, nil)
            } catch where Task.isCancelled {
                completionHandler(nil, nil, CocoaError(.userCancelled))
            } catch {
                completionHandler(nil, nil, error)
            }
        }
        progress.cancellationHandler = { task.cancel() }
        return progress
    }

    private func verify(_ url: URL, equals record: VaultFilesEntry) throws {
        let handle = try FileHandle(forReadingFrom: url)
        defer { try? handle.close() }
        var digest = SHA256()
        var size: Int64 = 0
        while let chunk = try handle.read(upToCount: 1024 * 1024), !chunk.isEmpty {
            try Task.checkCancellation()
            size += Int64(chunk.count)
            guard size <= record.size else { throw CocoaError(.fileReadCorruptFile) }
            digest.update(data: chunk)
        }
        let hash = digest.finalize().map { String(format: "%02x", $0) }.joined()
        guard size == record.size, hash == record.sha256 else {
            throw CocoaError(.fileReadCorruptFile)
        }
    }

    func enumerator(
        for containerItemIdentifier: NSFileProviderItemIdentifier, request: NSFileProviderRequest
    ) throws -> NSFileProviderEnumerator {
        _ = try authenticatedClient()
        return VaultFilesEnumerator(container: containerItemIdentifier, snapshots: snapshots, makeClient: authenticatedClient)
    }

    func createItem(
        basedOn itemTemplate: NSFileProviderItem, fields: NSFileProviderItemFields, contents url: URL?,
        options: NSFileProviderCreateItemOptions, request: NSFileProviderRequest,
        completionHandler: @escaping (NSFileProviderItem?, NSFileProviderItemFields, Bool, Error?) -> Void
    ) -> Progress {
        completionHandler(nil, [], false, CocoaError(.fileWriteNoPermission))
        return Progress(totalUnitCount: 0)
    }

    func modifyItem(
        _ item: NSFileProviderItem, baseVersion version: NSFileProviderItemVersion,
        changedFields: NSFileProviderItemFields, contents newContents: URL?,
        options: NSFileProviderModifyItemOptions, request: NSFileProviderRequest,
        completionHandler: @escaping (NSFileProviderItem?, NSFileProviderItemFields, Bool, Error?) -> Void
    ) -> Progress {
        completionHandler(nil, [], false, CocoaError(.fileWriteNoPermission))
        return Progress(totalUnitCount: 0)
    }

    func deleteItem(
        identifier: NSFileProviderItemIdentifier, baseVersion version: NSFileProviderItemVersion,
        options: NSFileProviderDeleteItemOptions, request: NSFileProviderRequest,
        completionHandler: @escaping (Error?) -> Void
    ) -> Progress {
        completionHandler(CocoaError(.fileWriteNoPermission))
        return Progress(totalUnitCount: 0)
    }
}

private final class VaultFilesItem: NSObject, NSFileProviderItemProtocol {
    let record: VaultFilesEntry?

    init(record: VaultFilesEntry?) { self.record = record }

    var itemIdentifier: NSFileProviderItemIdentifier {
        record.map { NSFileProviderItemIdentifier(rawValue: $0.id) } ?? .rootContainer
    }

    var parentItemIdentifier: NSFileProviderItemIdentifier { .rootContainer }

    var filename: String {
        guard let record else { return "Sicherpfad" }
        let name = record.filename as NSString
        let originalExtension = name.pathExtension
        let ext = originalExtension.utf8.count <= 24 ? originalExtension : ""
        let originalStem = ext.isEmpty ? record.filename : name.deletingPathExtension
        var stem = ""
        var utf8Count = 0
        for character in originalStem {
            let length = String(character).utf8.count
            if utf8Count + length > 120 { break }
            utf8Count += length
            stem.append(character)
        }
        let suffix = ext.isEmpty ? "" : ".\(ext)"
        return "\(stem.isEmpty ? "Datei" : stem) — \(record.id)\(suffix)"
    }

    var contentType: UTType {
        guard let record else { return .folder }
        let ext = (record.filename as NSString).pathExtension
        return UTType(filenameExtension: ext) ?? .data
    }

    var documentSize: NSNumber? { record.map { NSNumber(value: $0.size) } }

    var capabilities: NSFileProviderItemCapabilities {
        record == nil ? [.allowsContentEnumerating] : [.allowsReading, .allowsEvicting]
    }

    var itemVersion: NSFileProviderItemVersion {
        let contents = Data((record?.sha256 ?? "root").utf8)
        let filenameVersion = SHA256.hash(data: Data(filename.utf8))
        return NSFileProviderItemVersion(contentVersion: contents, metadataVersion: Data(filenameVersion))
    }
}

private actor VaultFilesSnapshots {
    private var anchors: [(NSFileProviderSyncAnchor, NSFileProviderItemIdentifier, [String: VaultFilesEntry])] = []

    func get(_ anchor: NSFileProviderSyncAnchor,
             for container: NSFileProviderItemIdentifier) -> [String: VaultFilesEntry]? {
        anchors.first { $0.0 == anchor && $0.1 == container }?.2
    }

    func remember(_ records: [String: VaultFilesEntry],
                  for container: NSFileProviderItemIdentifier) -> NSFileProviderSyncAnchor {
        let anchor = NSFileProviderSyncAnchor(Data(UUID().uuidString.utf8))
        anchors.append((anchor, container, records))
        if anchors.count > 4 { anchors.removeFirst() }
        return anchor
    }
}

private final class VaultFilesEnumerator: NSObject, NSFileProviderEnumerator {
    private let container: NSFileProviderItemIdentifier
    private let snapshots: VaultFilesSnapshots
    private let makeClient: () throws -> VaultFilesHTTP
    private let lock = NSLock()
    private var tasks: [UUID: Task<Void, Never>] = [:]
    private var invalidated = false

    init(container: NSFileProviderItemIdentifier, snapshots: VaultFilesSnapshots,
         makeClient: @escaping () throws -> VaultFilesHTTP) {
        self.container = container
        self.snapshots = snapshots
        self.makeClient = makeClient
    }

    private var isCollection: Bool { container == .rootContainer || container == .workingSet }

    func invalidate() {
        lock.lock()
        invalidated = true
        let running = Array(tasks.values)
        tasks.removeAll()
        lock.unlock()
        for task in running { task.cancel() }
    }

    func enumerateItems(for observer: NSFileProviderEnumerationObserver, startingAt page: NSFileProviderPage) {
        run {
            do {
                let client = try self.makeClient()
                guard self.isCollection else {
                    observer.finishEnumerating(upTo: nil)
                    return
                }
                let pageText = String(data: page.rawValue, encoding: .utf8)
                let after = pageText.flatMap { $0.hasPrefix("after:") ? String($0.dropFirst(6)) : nil }
                let result = try await client.page(after: after)
                try Task.checkCancellation()
                _ = try self.makeClient()
                observer.didEnumerate(result.items.map { VaultFilesItem(record: $0) })
                observer.finishEnumerating(upTo: result.next.map { NSFileProviderPage(Data("after:\($0)".utf8)) })
            } catch {
                observer.finishEnumeratingWithError(error)
            }
        }
    }

    func currentSyncAnchor(completionHandler: @escaping @Sendable (NSFileProviderSyncAnchor?) -> Void) {
        run {
            guard let records = try? await self.readSnapshot() else {
                completionHandler(nil)
                return
            }
            completionHandler(await self.snapshots.remember(records, for: self.container))
        }
    }

    func enumerateChanges(for observer: NSFileProviderChangeObserver, from anchor: NSFileProviderSyncAnchor) {
        run {
            do {
                _ = try self.makeClient()
                guard let previous = await self.snapshots.get(anchor, for: self.container) else {
                    throw vaultFilesError(.syncAnchorExpired)
                }
                let current = try await self.readSnapshot()
                let updates = current.values.filter { previous[$0.id] != $0 }
                let deleted = previous.keys.filter { current[$0] == nil }
                if !updates.isEmpty { observer.didUpdate(updates.map { VaultFilesItem(record: $0) }) }
                if !deleted.isEmpty {
                    observer.didDeleteItems(withIdentifiers: deleted.map { NSFileProviderItemIdentifier(rawValue: $0) })
                }
                let next = await self.snapshots.remember(current, for: self.container)
                observer.finishEnumeratingChanges(upTo: next, moreComing: false)
            } catch {
                observer.finishEnumeratingWithError(error)
            }
        }
    }

    private func readSnapshot() async throws -> [String: VaultFilesEntry] {
        let client = try makeClient()
        if !isCollection {
            do {
                let entry = try await client.item(id: container.rawValue)
                _ = try makeClient()
                return [entry.id: entry]
            } catch let error as NSError where error.domain == NSFileProviderErrorDomain
                && error.code == NSFileProviderError.Code.noSuchItem.rawValue {
                return [:]
            }
        }

        var snapshot: [String: VaultFilesEntry] = [:]
        var after: String?
        repeat {
            try Task.checkCancellation()
            let page = try await client.page(after: after)
            for item in page.items { snapshot[item.id] = item }
            if let next = page.next, next <= (after ?? "") { throw vaultFilesError(.pageExpired) }
            after = page.next
        } while after != nil
        _ = try makeClient()
        return snapshot
    }

    private func run(_ operation: @escaping () async -> Void) {
        lock.lock()
        defer { lock.unlock() }
        let id = UUID()
        let task = Task {
            await operation()
            self.finish(id)
        }
        if invalidated {
            task.cancel()
        } else {
            tasks[id] = task
        }
    }

    private func finish(_ id: UUID) {
        lock.lock()
        defer { lock.unlock() }
        tasks.removeValue(forKey: id)
    }
}
