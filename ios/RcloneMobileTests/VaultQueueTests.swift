import Foundation
import XCTest
@testable import RcloneMobile

final class VaultQueueTests: XCTestCase {
    func testBisyncVaultTargetsRemoteAndExplicitLocalConsentChangesScope() throws {
        let server = URL(string: "https://backup.example")!
        let bisync = VaultQueueScope(serverURL: server, username: "admin", pairID: "photos", source: "/photos", target: "cloud:/Photos", direction: "bisync")
        XCTAssertEqual(bisync.destinationDescription, "cloud:/Photos")
        let pull = VaultQueueScope(serverURL: server, username: "admin", pairID: "photos", source: "/photos", target: "cloud:/Photos", direction: "pull")
        let approved = VaultQueueScope(serverURL: server, username: "admin", pairID: "photos", source: "/photos", target: "cloud:/Photos", direction: "pull", localOnly: true)
        XCTAssertEqual(pull.destinationDescription, "/photos")
        XCTAssertNotEqual(pull.key, approved.key)
        let legacy = Data(#"{"server":"https://backup.example","username":"admin","pairID":"photos","source":"/photos","target":"cloud:/Photos","direction":"pull"}"#.utf8)
        XCTAssertNil(try JSONDecoder().decode(VaultQueueScope.self, from: legacy).localOnly)
    }

    private func scope(server: String = "https://backup.example", user: String = "admin", pair: String = "photos", target: String = "cloud:/Photos") -> VaultQueueScope {
        VaultQueueScope(serverURL: URL(string: server)!, username: user, pairID: pair,
            source: "/photos", target: target, direction: "push")
    }

    func testScopeCanonicalizationAndAccountTargetIsolation() {
        let canonical = scope(server: "HTTPS://BACKUP.EXAMPLE:443/")
        XCTAssertEqual(canonical.key, scope().key)
        XCTAssertNotEqual(scope().key, scope(server: "http://backup.example").key)
        XCTAssertNotEqual(scope().key, scope(server: "https://backup.example:8001").key)
        XCTAssertNotEqual(scope().key, scope(user: "other").key)
        XCTAssertNotEqual(scope().key, scope(pair: "other").key)
        XCTAssertNotEqual(scope().key, scope(target: "cloud:/New").key)
        XCTAssertFalse(scope(server: "https://user:secret@backup.example").server.contains("secret"))
    }

    func testQueueSurvivesRecreationWithUploadIDAndPreservesOriginal() throws {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let source = folder.appendingPathComponent("original.txt")
        try Data("saved bytes".utf8).write(to: source)
        let first = VaultQueueStore(root: folder.appendingPathComponent("queue"))
        var entry = try first.stage(source, filename: "original.txt", sourceType: "file", scope: scope())
        entry.uploadID = "server-upload"
        entry.received = 4
        entry.state = "error"
        entry.lastError = "offline"
        try first.save(entry)
        let relaunched = VaultQueueStore(root: first.root)
        let recovered = try XCTUnwrap(relaunched.entries(for: scope()).first)
        XCTAssertEqual(recovered.uploadID, "server-upload")
        XCTAssertEqual(recovered.received, 4)
        XCTAssertEqual(try Data(contentsOf: relaunched.payload(for: recovered)), Data("saved bytes".utf8))
        XCTAssertTrue(try relaunched.entries(for: scope(user: "other")).isEmpty)
        try relaunched.remove(recovered)
        XCTAssertTrue(FileManager.default.fileExists(atPath: source.path))
        XCTAssertTrue(try relaunched.entries(for: scope()).isEmpty)
    }

    func testSharedInboxImportIsAtomicAndIdempotent() throws {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let source = folder.appendingPathComponent("photo.jpg")
        try Data("photo bytes".utf8).write(to: source)
        let inbox = try VaultInbox(root: folder.appendingPathComponent("inbox"))
        let item = try inbox.stage(source, filename: "../../photo.jpg", sourceType: "photo")
        XCTAssertEqual(item.filename, "photo.jpg")
        try FileManager.default.createDirectory(at: inbox.root.appendingPathComponent(".pending-crash"), withIntermediateDirectories: true)
        XCTAssertEqual(try inbox.items().map(\.id), [item.id])
        let queue = VaultQueueStore(root: folder.appendingPathComponent("queue"))
        _ = try queue.stage(inbox.payload(for: item), filename: item.filename, sourceType: item.sourceType, scope: scope(), id: item.id)
        // Crash after queue commit but before inbox removal: importing again
        // reuses the same committed entry instead of uploading a second copy.
        _ = try queue.stage(inbox.payload(for: item), filename: item.filename, sourceType: item.sourceType, scope: scope(), id: item.id)
        try inbox.remove(item)
        XCTAssertEqual(try queue.entries(for: scope()).count, 1)
        XCTAssertTrue(try inbox.items().isEmpty)
        XCTAssertTrue(FileManager.default.fileExists(atPath: source.path))
    }

    func testChangedOrDeletedTargetRetainsExportableQueueAndExplicitReassignmentResetsRemoteID() throws {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let source = folder.appendingPathComponent("file.txt")
        try Data("private bytes".utf8).write(to: source)
        let store = VaultQueueStore(root: folder.appendingPathComponent("queue"))
        var entry = try store.stage(source, filename: "file.txt", sourceType: "file", scope: scope())
        entry.uploadID = "old-remote-id"
        entry.received = 5
        try store.save(entry)
        let newScope = scope(target: "cloud:/New")
        XCTAssertTrue(try store.entries(for: newScope).isEmpty)
        let unassigned = try store.unassignedEntries(for: newScope, activeScopeKeys: [newScope.key])
        XCTAssertEqual(unassigned.map(\.id), [entry.id])
        XCTAssertEqual(unassigned.first?.destinationDescription, "cloud:/Photos")
        XCTAssertTrue(try store.unassignedEntries(for: scope(user: "other"), activeScopeKeys: []).isEmpty)
        let exported = try store.export(entry)
        defer { try? FileManager.default.removeItem(at: exported.deletingLastPathComponent()) }
        XCTAssertEqual(try Data(contentsOf: exported), Data("private bytes".utf8))
        XCTAssertTrue(FileManager.default.fileExists(atPath: try store.payload(for: entry).path))
        XCTAssertThrowsError(try store.reassign(entry, to: scope(user: "other")))
        try store.reassign(entry, to: newScope)
        let reassigned = try XCTUnwrap(store.entries(for: newScope).first)
        XCTAssertNil(reassigned.uploadID)
        XCTAssertEqual(reassigned.received, 0)
        XCTAssertEqual(reassigned.sha256, entry.sha256)
        XCTAssertTrue(try store.entries(for: scope()).isEmpty)
    }

    @MainActor
    func testInactiveViewGateKeepsQueueAndSendsNoRequest() async throws {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let source = folder.appendingPathComponent("file.txt")
        try Data("bytes".utf8).write(to: source)
        let store = VaultQueueStore(root: folder.appendingPathComponent("queue"))
        let entry = try store.stage(source, filename: "file.txt", sourceType: "file", scope: scope())
        VaultResumeURLProtocol.reset(digest: entry.sha256)
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [VaultResumeURLProtocol.self]
        let client = APIClient(baseURL: URL(string: "https://backup.example")!, session: URLSession(configuration: configuration))
        let model = VaultTransferModel(queueStore: store)
        await model.resumeQueue(scope: scope(), using: client) { false }
        XCTAssertTrue(VaultResumeURLProtocol.recordedRequests().isEmpty)
        XCTAssertEqual(try store.entries(for: scope()).map(\.id), [entry.id])
        XCTAssertTrue(FileManager.default.fileExists(atPath: try store.payload(for: entry).path))
    }

    @MainActor
    func testRelaunchResumesKnownUploadAtServerOffsetWithoutCreatingAnother() async throws {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let source = folder.appendingPathComponent("file.txt")
        try Data("0123456789".utf8).write(to: source)
        let store = VaultQueueStore(root: folder.appendingPathComponent("queue"))
        var entry = try store.stage(source, filename: "file.txt", sourceType: "file", scope: scope())
        entry.uploadID = "existing-upload"
        entry.received = 8
        try store.save(entry)
        VaultResumeURLProtocol.reset(digest: entry.sha256)
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [VaultResumeURLProtocol.self]
        let cookies = try XCTUnwrap(configuration.httpCookieStorage)
        cookies.setCookie(try XCTUnwrap(HTTPCookie(properties: [
            .name: APIClient.csrfCookie, .value: "test", .domain: "backup.example", .path: "/"
        ])))
        let client = APIClient(baseURL: URL(string: "https://backup.example")!,
            session: URLSession(configuration: configuration), cookieStorage: cookies)
        let transfer = VaultTransferModel(queueStore: VaultQueueStore(root: store.root), showsLiveActivity: false)
        var verifiedEntry: UUID?
        await transfer.resumeQueue(scope: scope(), using: client, onVerified: { confirmed in
            XCTAssertEqual(confirmed.state, "ready")
            XCTAssertEqual(try store.entries(for: self.scope()).map(\.id), [entry.id])
            verifiedEntry = confirmed.id
        }, refreshAfterTransfer: false) { true }
        XCTAssertNil(transfer.errorMessage)
        XCTAssertEqual(verifiedEntry, entry.id)
        XCTAssertTrue(try store.entries(for: scope()).isEmpty)
        let requests = VaultResumeURLProtocol.recordedRequests()
        XCTAssertFalse(requests.contains { $0.httpMethod == "POST" && $0.url?.path == "/api/vault/uploads" })
        let chunk = try XCTUnwrap(requests.first { $0.httpMethod == "PUT" })
        XCTAssertEqual(URLComponents(url: try XCTUnwrap(chunk.url), resolvingAgainstBaseURL: false)?.query, "offset=4")
        XCTAssertTrue(FileManager.default.fileExists(atPath: source.path))
    }

    func testSharedInboxEnforcesByteCapAndAvailableDiskReserveBeforeCopy() throws {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let small = folder.appendingPathComponent("small.bin")
        let oversized = folder.appendingPathComponent("oversized.bin")
        try Data(repeating: 0x41, count: 64).write(to: small)
        try Data(repeating: 0x42, count: 60).write(to: oversized)

        let cappedInbox = try VaultInbox(
            root: folder.appendingPathComponent("capped"),
            maxInboxBytes: 100,
            minFreeReserveBytes: 0,
            availableBytesProvider: { _ in 10_000 }
        )
        _ = try cappedInbox.stage(small, filename: "small.bin", sourceType: "file")
        XCTAssertThrowsError(try cappedInbox.stage(oversized, filename: "oversized.bin", sourceType: "file")) { error in
            XCTAssertEqual(error as? VaultInboxError, .inboxQuotaExceeded(limitBytes: 100))
        }
        XCTAssertEqual(try cappedInbox.items().count, 1)

        let lowDiskInbox = try VaultInbox(
            root: folder.appendingPathComponent("low-disk"),
            maxInboxBytes: 10_000,
            minFreeReserveBytes: 500,
            availableBytesProvider: { _ in 200 }
        )
        XCTAssertThrowsError(try lowDiskInbox.stage(small, filename: "small.bin", sourceType: "file")) { error in
            XCTAssertEqual(error as? VaultInboxError, .insufficientDiskSpace)
        }
        XCTAssertTrue(try lowDiskInbox.items().isEmpty)
    }
}

private final class VaultResumeURLProtocol: URLProtocol {
    private static let lock = NSLock()
    private static var digest = ""
    private static var requests: [URLRequest] = []
    static func reset(digest: String) {
        lock.lock(); defer { lock.unlock() }
        self.digest = digest
        requests = []
    }
    static func recordedRequests() -> [URLRequest] {
        lock.lock(); defer { lock.unlock() }
        return requests
    }
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        Self.lock.lock()
        Self.requests.append(request)
        let digest = Self.digest
        Self.lock.unlock()
        let ready = request.url?.path.hasSuffix("complete") == true || request.url?.path.hasSuffix("library") == true
        let uploaded = request.httpMethod == "PUT"
        let item: [String: Any] = [
            "id": "existing-upload", "pair": "Fotos", "identity": "photos", "filename": "file.txt",
            "source_type": "file", "device_name": "Test", "size": 10, "sha256": digest,
            "received": ready || uploaded ? 10 : 4, "status": ready ? "ready" : uploaded ? "uploaded" : "receiving",
            "deduplicated": false, "verified": ready, "target_relative": "Sicherpfad/file.txt",
            "created_at": 100, "updated_at": 100
        ]
        let body: [String: Any]
        if request.url?.path.hasSuffix("library") == true {
            body = ["items": [item]]
        } else {
            body = item
        }
        let data = try! JSONSerialization.data(withJSONObject: body)
        let response = HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: "HTTP/1.1", headerFields: ["Content-Type": "application/json"])!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: data)
        client?.urlProtocolDidFinishLoading(self)
    }
    override func stopLoading() {}
}
