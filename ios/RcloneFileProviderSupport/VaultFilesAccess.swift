import FileProvider
import Foundation
import Security

struct VaultFilesGrant: Decodable {
    let token: String
    let expiresAt: TimeInterval

    enum CodingKeys: String, CodingKey {
        case token
        case expiresAt = "expires_at"
    }
}

struct VaultFilesCredential: Codable, Equatable {
    let server: URL
    let token: String
    let expiresAt: TimeInterval
    let domainID: String

    var domain: NSFileProviderDomain {
        NSFileProviderDomain(identifier: NSFileProviderDomainIdentifier(rawValue: domainID), displayName: "Sicherpfad")
    }

    var isExpired: Bool { expiresAt <= Date().timeIntervalSince1970 }
}

/// Only scoped read access is shared. The app's login cookies stay in its private Keychain.
enum VaultFilesKeychain {
    private static var query: [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: "de.oliverzimmermann.rclonesync.files",
            kSecAttrAccount as String: "vault-read-grant",
            kSecAttrAccessGroup as String: "group.de.oliverzimmermann.rclonesync"
        ]
    }

    static func load() -> VaultFilesCredential? {
        var read = query
        read[kSecReturnData as String] = true
        read[kSecMatchLimit as String] = kSecMatchLimitOne
        var item: CFTypeRef?
        guard SecItemCopyMatching(read as CFDictionary, &item) == errSecSuccess,
              let data = item as? Data else { return nil }
        return try? JSONDecoder().decode(VaultFilesCredential.self, from: data)
    }

    static func save(_ credential: VaultFilesCredential) throws {
        let data = try JSONEncoder().encode(credential)
        let value: [String: Any] = [kSecValueData as String: data]
        var status = SecItemUpdate(query as CFDictionary, value as CFDictionary)
        if status == errSecItemNotFound {
            var item = query.merging(value) { _, new in new }
            item[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
            status = SecItemAdd(item as CFDictionary, nil)
        }
        guard status == errSecSuccess else {
            throw NSError(
                domain: NSOSStatusErrorDomain,
                code: Int(status),
                userInfo: [NSLocalizedDescriptionKey: "Die Dateien-Freigabe konnte nicht im Schlüsselbund gespeichert werden."]
            )
        }
    }

    static func remove() {
        SecItemDelete(query as CFDictionary)
    }
}

struct VaultFilesEntry: Decodable, Equatable {
    let id: String
    let filename: String
    let size: Int64
    let sha256: String
}

struct VaultFilesPage: Decodable {
    let items: [VaultFilesEntry]
    let next: String?
}

func vaultFilesError(_ code: NSFileProviderError.Code) -> NSError {
    NSError(domain: NSFileProviderErrorDomain, code: code.rawValue)
}

private final class VaultFilesNoRedirects: NSObject, URLSessionTaskDelegate {
    func urlSession(
        _ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

struct VaultFilesHTTP {
    private static let session: URLSession = {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.httpShouldSetCookies = false
        configuration.httpCookieStorage = nil
        configuration.urlCredentialStorage = nil
        configuration.urlCache = nil
        configuration.timeoutIntervalForRequest = 180
        configuration.timeoutIntervalForResource = 1_800
        return URLSession(configuration: configuration, delegate: VaultFilesNoRedirects(), delegateQueue: nil)
    }()

    let credential: VaultFilesCredential

    private func request(_ segments: [String], after: String? = nil, method: String = "GET") throws -> URLRequest {
        let server = credential.server
        guard server.scheme?.lowercased() == "https", server.host != nil,
              server.user == nil, server.password == nil, server.query == nil, server.fragment == nil else {
            throw vaultFilesError(.notAuthenticated)
        }
        let path = (["api", "vault-files"] + segments).reduce(server) { $0.appendingPathComponent($1) }
        guard var components = URLComponents(url: path, resolvingAgainstBaseURL: false) else {
            throw URLError(.badURL)
        }
        if let after { components.queryItems = [URLQueryItem(name: "after", value: after)] }
        guard let url = components.url else { throw URLError(.badURL) }
        var result = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData)
        result.httpMethod = method
        result.setValue("Bearer \(credential.token)", forHTTPHeaderField: "Authorization")
        return result
    }

    func page(after: String?) async throws -> VaultFilesPage {
        try await read(["items"], after: after)
    }

    func item(id: String) async throws -> VaultFilesEntry {
        try validate(id: id)
        return try await read(["items", id])
    }

    func download(id: String) async throws -> URL {
        try validate(id: id)
        let (file, response) = try await Self.session.download(for: request(["items", id, "content"]))
        do {
            try verify(response)
            return file
        } catch {
            try? FileManager.default.removeItem(at: file)
            throw error
        }
    }

    func revoke() async {
        guard let request = try? request(["grant"], method: "DELETE") else { return }
        _ = try? await Self.session.data(for: request)
    }

    private func read<T: Decodable>(_ segments: [String], after: String? = nil) async throws -> T {
        let (data, response) = try await Self.session.data(for: request(segments, after: after))
        try verify(response)
        return try JSONDecoder().decode(T.self, from: data)
    }

    private func verify(_ response: URLResponse) throws {
        guard let response = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
        switch response.statusCode {
        case 200: return
        case 401, 403: throw vaultFilesError(.notAuthenticated)
        case 404: throw vaultFilesError(.noSuchItem)
        default: throw vaultFilesError(.serverUnreachable)
        }
    }

    private func validate(id: String) throws {
        guard !id.isEmpty, id.count <= 80, id.utf8.allSatisfy({
            (97...122).contains($0) || (48...57).contains($0) || $0 == 45
        }) else { throw vaultFilesError(.noSuchItem) }
    }
}
