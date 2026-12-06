import FileProvider
import Foundation

@MainActor
enum VaultFilesLocation {
    private static var pendingSignal: Task<Void, Never>?
    private static let pendingRemovalKey = "vaultFilesPendingDomainRemovals"

    private static func rememberRemoval(_ id: String) {
        var pending = UserDefaults.standard.stringArray(forKey: pendingRemovalKey) ?? []
        if !pending.contains(id) { pending.append(id) }
        UserDefaults.standard.set(pending, forKey: pendingRemovalKey)
    }

    private static func forgetRemoval(_ id: String) {
        let pending = UserDefaults.standard.stringArray(forKey: pendingRemovalKey) ?? []
        UserDefaults.standard.set(pending.filter { $0 != id }, forKey: pendingRemovalKey)
    }

    static func retryPendingRemovals() async {
        let pending = UserDefaults.standard.stringArray(forKey: pendingRemovalKey) ?? []
        for id in pending where VaultFilesKeychain.load()?.domainID != id {
            let domain = NSFileProviderDomain(
                identifier: NSFileProviderDomainIdentifier(rawValue: id),
                displayName: "Sicherpfad"
            )
            do {
                try await remove(domain)
                forgetRemoval(id)
            } catch {
                // Keep the ID so the next launch can retry OS domain cleanup.
            }
        }
    }

    static func activate(
        server: URL, grant: VaultFilesGrant, isCurrent: @MainActor () -> Bool
    ) async throws {
        guard isCurrent() else { throw CancellationError() }
        let previous = VaultFilesKeychain.load()
        let reusedDomainID = previous.flatMap { $0.server == server ? $0.domainID : nil }
        let credential = VaultFilesCredential(
            server: server, token: grant.token, expiresAt: grant.expiresAt,
            domainID: reusedDomainID ?? UUID().uuidString
        )
        do {
            guard !credential.isExpired else { throw vaultFilesError(.notAuthenticated) }
            try VaultFilesKeychain.save(credential)
            let existingDomains = try await domains()
            guard isCurrent() else { throw CancellationError() }
            if !existingDomains.contains(where: { $0.identifier == credential.domain.identifier }) {
                try await add(credential.domain)
            }
            guard isCurrent(), VaultFilesKeychain.load() == credential else {
                if VaultFilesKeychain.load()?.domainID != credential.domainID {
                    try? await remove(credential.domain)
                }
                throw CancellationError()
            }
        } catch {
            if VaultFilesKeychain.load() == credential {
                VaultFilesKeychain.remove()
                if let previous { try? VaultFilesKeychain.save(previous) }
            }
            Task { await VaultFilesHTTP(credential: credential).revoke() }
            throw error
        }
        if let previous, previous != credential {
            Task {
                if previous.domainID != credential.domainID { try? await remove(previous.domain) }
                await VaultFilesHTTP(credential: previous).revoke()
            }
        }
        signalChanges()
    }

    static func deactivate() async throws {
        guard let credential = removeCredential() else { return }
        Task { await VaultFilesHTTP(credential: credential).revoke() }
        try await remove(credential.domain)
        forgetRemoval(credential.domainID)
    }

    static func clearDeviceAccess() {
        guard let credential = removeCredential() else { return }
        Task {
            do {
                try await remove(credential.domain)
                forgetRemoval(credential.domainID)
            } catch {}
            await VaultFilesHTTP(credential: credential).revoke()
        }
    }

    private static func removeCredential() -> VaultFilesCredential? {
        pendingSignal?.cancel()
        pendingSignal = nil
        let credential = VaultFilesKeychain.load()
        if let credential {
            rememberRemoval(credential.domainID)
            VaultFilesKeychain.remove()
        }
        return credential
    }

    static func signalChanges() {
        guard pendingSignal == nil,
              let credential = VaultFilesKeychain.load(), !credential.isExpired else { return }
        pendingSignal = Task {
            do { try await Task.sleep(for: .milliseconds(750)) }
            catch { return }
            pendingSignal = nil
            guard VaultFilesKeychain.load() == credential,
                  let manager = NSFileProviderManager(for: credential.domain) else { return }
            manager.signalEnumerator(for: .rootContainer) { _ in }
            manager.signalEnumerator(for: .workingSet) { _ in }
        }
    }

    private static func domains() async throws -> [NSFileProviderDomain] {
        try await withCheckedThrowingContinuation { continuation in
            NSFileProviderManager.getDomainsWithCompletionHandler { domains, error in
                if let error { continuation.resume(throwing: error) }
                else { continuation.resume(returning: domains) }
            }
        }
    }

    private static func add(_ domain: NSFileProviderDomain) async throws {
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            NSFileProviderManager.add(domain) { error in
                if let error { continuation.resume(throwing: error) }
                else { continuation.resume() }
            }
        }
    }

    private static func remove(_ domain: NSFileProviderDomain) async throws {
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            NSFileProviderManager.remove(domain, mode: .removeAll) { _, error in
                if let error { continuation.resume(throwing: error) }
                else { continuation.resume() }
            }
        }
    }
}
