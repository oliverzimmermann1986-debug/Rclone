import Foundation
import XCTest
@testable import RcloneMobile

final class APIClientSessionTests: XCTestCase {
    func testPastedBrowserLoginUsesCanonicalNativeEndpoints() async throws {
        for prefix in ["", "/sicherpfad"] {
            let target = try ServerLoginTarget(address: "https://login.example\(prefix)/login?next=/security")
            let jar = URLSessionConfiguration.ephemeral.httpCookieStorage!
            RecordingLoginURLProtocol.reset(cookieStorage: jar)
            let configuration = URLSessionConfiguration.ephemeral
            configuration.protocolClasses = [RecordingLoginURLProtocol.self]
            configuration.httpCookieStorage = jar
            let session = URLSession(configuration: configuration)
            defer { session.invalidateAndCancel() }
            let client = APIClient(baseURL: target.url, session: session, cookieStorage: jar,
                sessionPersistence: LoginPersistenceSpy())

            try await client.login(username: "fixture", password: "fixture-password")

            XCTAssertEqual(RecordingLoginURLProtocol.requests,
                ["GET \(prefix)/api/auth/login", "POST \(prefix)/api/auth/login"])
        }
    }

    func testLoginCanDeferPersistenceUntilTheOwningAppSessionAcceptsIt() async throws {
        for flow in ["native", "legacy", "webauthn"] {
            let baseURL = try XCTUnwrap(URL(string: "https://login.example"))
            let jar = URLSessionConfiguration.ephemeral.httpCookieStorage!
            let configuration = URLSessionConfiguration.ephemeral
            if flow == "legacy" {
                LegacyLoginURLProtocol.reset(cookieStorage: jar)
                configuration.protocolClasses = [LegacyLoginURLProtocol.self]
            } else {
                RecordingLoginURLProtocol.reset(cookieStorage: jar)
                configuration.protocolClasses = [RecordingLoginURLProtocol.self]
            }
            configuration.httpCookieStorage = jar
            let session = URLSession(configuration: configuration)
            defer { session.invalidateAndCancel() }
            let store = LoginPersistenceSpy()
            let client = APIClient(baseURL: baseURL, session: session, cookieStorage: jar, sessionPersistence: store)
            client.deferSessionPersistenceUntilAccepted()
            if flow == "webauthn" {
                try await client.exchangeWebAuthnToken("fixture-token", verifier: "fixture-verifier")
            } else {
                try await client.login(username: "fixture", password: "fixture-password")
            }
            XCTAssertEqual(store.saveCount, 0, flow)
            client.setSessionPersistence(true)
            XCTAssertEqual(store.saveCount, 1, flow)
        }
    }

    func testLoginPersistenceRequiresHTTPSForNativeLegacyAndWebAuthnFlows() async throws {
        for scheme in ["http", "https"] {
            for flow in ["native", "legacy", "webauthn"] {
                let baseURL = try XCTUnwrap(URL(string: "\(scheme)://login.example"))
                let jar = URLSessionConfiguration.ephemeral.httpCookieStorage!
                let configuration = URLSessionConfiguration.ephemeral
                if flow == "legacy" {
                    LegacyLoginURLProtocol.reset(cookieStorage: jar)
                    configuration.protocolClasses = [LegacyLoginURLProtocol.self]
                } else {
                    RecordingLoginURLProtocol.reset(cookieStorage: jar)
                    configuration.protocolClasses = [RecordingLoginURLProtocol.self]
                }
                configuration.httpCookieStorage = jar
                let session = URLSession(configuration: configuration)
                defer { session.invalidateAndCancel() }
                let store = LoginPersistenceSpy()
                let client = APIClient(baseURL: baseURL, session: session, cookieStorage: jar, sessionPersistence: store)
                if flow == "webauthn" {
                    try await client.exchangeWebAuthnToken("fixture-token", verifier: "fixture-verifier")
                } else {
                    try await client.login(username: "fixture", password: "fixture-password")
                }
                XCTAssertTrue(jar.cookies(for: baseURL)?.contains { $0.name == APIClient.sessionCookie } == true)
                XCTAssertEqual(store.saveCount, scheme == "https" ? 1 : 0, "\(scheme) \(flow)")
                XCTAssertEqual(store.loadCount, scheme == "https" ? 1 : 0)
            }
        }
    }

    func testUserFacingConnectionErrorsAreRecoveryOriented() {
        XCTAssertEqual(
            APIError.invalidResponse.errorDescription,
            "Die Serverantwort konnte nicht geprüft werden. Prüfe, ob die Adresse zu deinem Sicherpfad-Server gehört, und versuche es erneut."
        )
        XCTAssertEqual(
            APIError.incompatibleResponse(resource: "Anmeldung").errorDescription,
            "Anmeldung konnte nicht gelesen werden. Aktualisiere Server oder App und versuche es erneut."
        )
        XCTAssertEqual(
            APIError.serverFeatureUnavailable(feature: "Neue Ordner").errorDescription,
            "Diese Serverversion unterstützt „Neue Ordner“ noch nicht. Aktualisiere den Sicherpfad-Server und versuche es erneut."
        )
        XCTAssertFalse(APIError.invalidResponse.errorDescription?.contains("HTTP") == true)
    }

    func testSharedNativeLoginContractFixturesDecode() throws {
        let url = try XCTUnwrap(
            Bundle(for: Self.self).url(
                forResource: "native_login_contract",
                withExtension: "json"
            )
        )
        let root = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? [String: Any]
        )
        let challengeFixture = try XCTUnwrap(root["challenge"] as? [String: Any])
        let challengeBody = try XCTUnwrap(challengeFixture["body"])
        let challengeData = try JSONSerialization.data(withJSONObject: challengeBody)
        let challenge = try JSONDecoder().decode(NativeLoginChallenge.self, from: challengeData)
        XCTAssertEqual(challenge.status, "csrf_ready")
        XCTAssertFalse(challenge.loginCSRF.isEmpty)

        let outcomes = try XCTUnwrap(root["outcomes"] as? [[String: Any]])
        XCTAssertEqual(Set(outcomes.compactMap { $0["name"] as? String }), Set([
            "success", "invalid_credentials", "rate_limited", "csrf_failed", "origin_failed"
        ]))
        for fixture in outcomes {
            let body = try XCTUnwrap(fixture["body"])
            let data = try JSONSerialization.data(withJSONObject: body)
            let decoded = try JSONDecoder().decode(NativeLoginResponse.self, from: data)
            XCTAssertEqual(decoded.status, fixture["name"] as? String)
        }
    }

    func testLoginUsesBoundedRequestsWithoutBlockingOnConfigRefresh() async throws {
        let baseURL = try XCTUnwrap(URL(string: "http://192.168.50.10:8001"))
        let cookieStorage = HTTPCookieStorage.sharedCookieStorage(
            forGroupContainerIdentifier: "APIClientLoginTimeoutTests-\(UUID().uuidString)"
        )
        RecordingLoginURLProtocol.reset(cookieStorage: cookieStorage)
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [RecordingLoginURLProtocol.self]
        configuration.httpCookieStorage = cookieStorage
        configuration.httpShouldSetCookies = true
        let loginSession = URLSession(configuration: configuration)
        let client = APIClient(
            baseURL: baseURL,
            session: loginSession,
            loginSession: loginSession,
            cookieStorage: cookieStorage
        )

        try await client.login(username: "admin", password: "secret")

        XCTAssertEqual(
            RecordingLoginURLProtocol.requests,
            ["GET /api/auth/login", "POST /api/auth/login"]
        )
        XCTAssertEqual(RecordingLoginURLProtocol.timeouts.count, 2)
        XCTAssertTrue(RecordingLoginURLProtocol.timeouts.allSatisfy { $0 <= 8.1 })
    }

    func testLoginFallsBackToCSRFProtectedWebContractOnOlderServer() async throws {
        let baseURL = try XCTUnwrap(URL(string: "http://192.168.50.10"))
        let cookieStorage = HTTPCookieStorage.sharedCookieStorage(
            forGroupContainerIdentifier: "APIClientLegacyLoginTests-\(UUID().uuidString)"
        )
        LegacyLoginURLProtocol.reset(cookieStorage: cookieStorage)
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [LegacyLoginURLProtocol.self]
        configuration.httpCookieStorage = cookieStorage
        configuration.httpShouldSetCookies = true
        let loginSession = URLSession(configuration: configuration)
        let client = APIClient(
            baseURL: baseURL,
            session: loginSession,
            loginSession: loginSession,
            cookieStorage: cookieStorage
        )

        try await client.login(username: "admin", password: "sicher & geheim")

        XCTAssertEqual(
            LegacyLoginURLProtocol.requests,
            ["GET /api/auth/login", "GET /login", "POST /login"]
        )
        XCTAssertEqual(LegacyLoginURLProtocol.timeouts.count, 3)
        XCTAssertTrue(LegacyLoginURLProtocol.timeouts.allSatisfy { $0 <= 8.1 })
        XCTAssertTrue(LegacyLoginURLProtocol.postBody?.contains("login_csrf=legacy-login-csrf-token") == true)
        XCTAssertTrue(LegacyLoginURLProtocol.postBody?.contains("password=sicher%20%26%20geheim") == true)
    }

    func testLogoutClearsOnlyServerCookiesWhenRequestFails() async throws {
        let baseURL = try XCTUnwrap(URL(string: "https://backup.example.de"))
        let unrelatedURL = try XCTUnwrap(URL(string: "https://notbackup.example.de"))
        let cookieStorage = HTTPCookieStorage.sharedCookieStorage(
            forGroupContainerIdentifier: "APIClientSessionTests-\(UUID().uuidString)"
        )
        let sessionCookie = try XCTUnwrap(cookie(named: APIClient.sessionCookie, value: "session", domain: "backup.example.de"))
        let csrfCookie = try XCTUnwrap(cookie(named: APIClient.csrfCookie, value: "csrf", domain: "backup.example.de"))
        let unrelatedCookie = try XCTUnwrap(cookie(named: APIClient.sessionCookie, value: "other", domain: "notbackup.example.de"))
        cookieStorage.setCookie(sessionCookie)
        cookieStorage.setCookie(csrfCookie)
        cookieStorage.setCookie(unrelatedCookie)

        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [FailingURLProtocol.self]
        let client = APIClient(
            baseURL: baseURL,
            session: URLSession(configuration: configuration),
            cookieStorage: cookieStorage
        )

        do {
            try await client.logout()
            XCTFail("Logout should surface the network failure")
        } catch {
            XCTAssertEqual((error as? URLError)?.code, .cannotConnectToHost)
        }

        let remainingServerNames = cookieStorage.cookies(for: baseURL)?.map(\.name) ?? []
        XCTAssertFalse(remainingServerNames.contains(APIClient.sessionCookie))
        XCTAssertFalse(remainingServerNames.contains(APIClient.csrfCookie))
        XCTAssertEqual(
            cookieStorage.cookies(for: unrelatedURL)?.first { $0.name == APIClient.sessionCookie }?.value,
            "other"
        )
    }

    private func cookie(named name: String, value: String, domain: String) -> HTTPCookie? {
        HTTPCookie(properties: [
            .domain: domain,
            .path: "/",
            .name: name,
            .value: value,
            .secure: "TRUE"
        ])
    }

    func testPartialLogoutResponseIsReturnedWhileLocalCookiesAreCleared() async throws {
        let baseURL = try XCTUnwrap(URL(string: "https://backup.example.de"))
        let cookieStorage = HTTPCookieStorage.sharedCookieStorage(
            forGroupContainerIdentifier: "APIClientPartialLogoutTests-\(UUID().uuidString)"
        )
        cookieStorage.setCookie(try XCTUnwrap(cookie(
            named: APIClient.sessionCookie,
            value: "session",
            domain: "backup.example.de"
        )))
        cookieStorage.setCookie(try XCTUnwrap(cookie(
            named: APIClient.csrfCookie,
            value: "csrf",
            domain: "backup.example.de"
        )))
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [PartialLogoutURLProtocol.self]
        let client = APIClient(
            baseURL: baseURL,
            session: URLSession(configuration: configuration),
            cookieStorage: cookieStorage
        )

        let result = try await client.logout()

        XCTAssertFalse(result.globalRevocation)
        XCTAssertTrue(result.localSessionCleared)
        XCTAssertEqual(result.detail, "Andere Sitzungen bleiben möglicherweise aktiv.")
        let remainingNames = cookieStorage.cookies(for: baseURL)?.map(\.name) ?? []
        XCTAssertFalse(remainingNames.contains(APIClient.sessionCookie))
        XCTAssertFalse(remainingNames.contains(APIClient.csrfCookie))
    }

    func testConfigWriteMapsConflictRevisionPasswordAndValidationPrecisely() async throws {
        let cases: [(String, APIError)] = [
            ("conflict.example", .configConflict(message: "Parallel geändert", currentRevision: "r2")),
            ("revision.example", .configRevisionRequired(message: "Revision fehlt", currentRevision: "r2")),
            ("password.example", .configReauthenticationRequired(message: "Passwort nötig")),
            ("validation.example", .configValidation(errors: ["Name fehlt"]))
        ]
        for (host, expected) in cases {
            let baseURL = try XCTUnwrap(URL(string: "https://\(host)"))
            let cookieStorage = HTTPCookieStorage.sharedCookieStorage(
                forGroupContainerIdentifier: "APIClientConfigTests-\(UUID().uuidString)"
            )
            cookieStorage.setCookie(try XCTUnwrap(cookie(
                named: APIClient.csrfCookie,
                value: "csrf",
                domain: host
            )))
            let configuration = URLSessionConfiguration.ephemeral
            configuration.protocolClasses = [ConfigErrorURLProtocol.self]
            let client = APIClient(
                baseURL: baseURL,
                session: URLSession(configuration: configuration),
                cookieStorage: cookieStorage
            )
            let snapshot = ConfigSnapshot(
                revision: "r1",
                backup: BackupConfig(
                    enabled: true,
                    timezone: "Europe/Berlin",
                    defaultSchedule: "manual",
                    pairs: []
                )
            )

            do {
                _ = try await client.updateConfig(snapshot, currentPassword: nil)
                XCTFail("\(host) should fail")
            } catch let error as APIError {
                XCTAssertEqual(error, expected)
            }
        }
    }

    func testRouteSpecificRevisionAndPasswordErrorsRemainActionable() async throws {
        let baseURL = try XCTUnwrap(URL(string: "https://operations.example"))
        let cookieStorage = HTTPCookieStorage.sharedCookieStorage(
            forGroupContainerIdentifier: "APIClientOperationTests-\(UUID().uuidString)"
        )
        cookieStorage.setCookie(try XCTUnwrap(cookie(
            named: APIClient.csrfCookie,
            value: "csrf",
            domain: "operations.example"
        )))
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [OperationErrorURLProtocol.self]
        let client = APIClient(
            baseURL: baseURL,
            session: URLSession(configuration: configuration),
            cookieStorage: cookieStorage
        )

        do {
            _ = try await client.saveFilterFile(FilterFileSaveRequest(content: "- *.tmp", revision: "old", currentPassword: "test-password"))
            XCTFail("Filter conflict expected")
        } catch let error as APIError {
            XCTAssertEqual(error, .revisionConflict(message: "Filter parallel geändert", currentRevision: "new"))
        }

        do {
            _ = try await client.changePassword(current: "wrong", new: "a-new-password")
            XCTFail("Password error expected")
        } catch let error as APIError {
            XCTAssertEqual(error, .reauthenticationRequired(message: "Aktuelles Passwort falsch"))
        }
    }

    func testRunAllDefinitionsUsesCanonicalRouteAndDryRunQuery() async throws {
        let baseURL = try XCTUnwrap(URL(string: "https://run-all.example"))
        let cookieStorage = HTTPCookieStorage.sharedCookieStorage(
            forGroupContainerIdentifier: "APIClientRunAllTests-\(UUID().uuidString)"
        )
        cookieStorage.setCookie(try XCTUnwrap(cookie(
            named: APIClient.csrfCookie,
            value: "csrf",
            domain: "run-all.example"
        )))
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [RunAllURLProtocol.self]
        let client = APIClient(
            baseURL: baseURL,
            session: URLSession(configuration: configuration),
            cookieStorage: cookieStorage
        )

        let result = try await client.runAllJobDefinitions(dryRun: false)

        XCTAssertTrue(result.ok)
        XCTAssertEqual(result.jobID, 91)
        XCTAssertEqual(result.startedDefinitions.map(\.definitionID), ["daily"])
        XCTAssertEqual(result.queuedDefinitions.map(\.definitionID), ["weekly"])
        XCTAssertEqual(result.definitions.map(\.state), ["started", "queued"])
    }

    func testRetryJobUsesCanonicalRevisionSafeRoute() async throws {
        let baseURL = try XCTUnwrap(URL(string: "https://retry.example"))
        let cookieStorage = HTTPCookieStorage.sharedCookieStorage(
            forGroupContainerIdentifier: "APIClientRetryTests-\(UUID().uuidString)"
        )
        cookieStorage.setCookie(try XCTUnwrap(cookie(
            named: APIClient.csrfCookie,
            value: "csrf",
            domain: "retry.example"
        )))
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [RetryJobURLProtocol.self]
        let client = APIClient(
            baseURL: baseURL,
            session: URLSession(configuration: configuration),
            cookieStorage: cookieStorage
        )

        let result = try await client.retryJob(id: 42, dryRun: false)

        XCTAssertTrue(result.ok)
        XCTAssertEqual(result.jobID, 43)
    }

    func testEveryStorageSizeRequestUsesServerCompatibleTimeout() async throws {
        StorageTimeoutURLProtocol.timeout = nil
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [StorageTimeoutURLProtocol.self]
        let client = APIClient(
            baseURL: try XCTUnwrap(URL(string: "https://storage.example")),
            session: URLSession(configuration: configuration)
        )

        let result = try await client.getStorage(includeSizes: true, forceRefresh: false)

        XCTAssertEqual(result.pairs.count, 0)
        XCTAssertGreaterThanOrEqual(try XCTUnwrap(StorageTimeoutURLProtocol.timeout), 85)
    }

    func testMalformedStorageResponseNamesTheAffectedArea() async throws {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [MalformedStorageURLProtocol.self]
        let client = APIClient(
            baseURL: try XCTUnwrap(URL(string: "https://storage.example")),
            session: URLSession(configuration: configuration)
        )

        do {
            _ = try await client.getStorage(includeSizes: false, forceRefresh: false)
            XCTFail("Malformed storage response should fail")
        } catch let error as APIError {
            XCTAssertEqual(
                error,
                .incompatibleResponse(resource: "Dateizahlen und Größen")
            )
        }
    }

    func testRemoteBrowserUsesCanonicalRcloneRouteAndPreservesPath() async throws {
        BrowseURLProtocol.requestURL = nil
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [BrowseURLProtocol.self]
        let client = APIClient(
            baseURL: try XCTUnwrap(URL(string: "https://browse.example")),
            session: URLSession(configuration: configuration)
        )

        let result = try await client.browseRemote(path: "pcloud:/Fotos & Familie")

        XCTAssertEqual(result.path, "pcloud:/Fotos & Familie")
        let components = try XCTUnwrap(
            BrowseURLProtocol.requestURL.flatMap {
                URLComponents(url: $0, resolvingAgainstBaseURL: false)
            }
        )
        XCTAssertEqual(components.path, "/api/browse/rclone")
        XCTAssertEqual(components.queryItems?.first(where: { $0.name == "path" })?.value, "pcloud:/Fotos & Familie")
    }

    func testCreateDirectoryUsesProtectedJSONEndpoint() async throws {
        CreateDirectoryURLProtocol.request = nil
        CreateDirectoryURLProtocol.requestBody = nil
        let baseURL = try XCTUnwrap(URL(string: "https://browse.example"))
        let cookieStorage = HTTPCookieStorage.sharedCookieStorage(
            forGroupContainerIdentifier: "APIClientCreateDirectoryTests-\(UUID().uuidString)"
        )
        cookieStorage.setCookie(try XCTUnwrap(cookie(
            named: APIClient.csrfCookie,
            value: "csrf-create-folder",
            domain: "browse.example"
        )))
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [CreateDirectoryURLProtocol.self]
        configuration.httpCookieStorage = cookieStorage
        let client = APIClient(
            baseURL: baseURL,
            session: URLSession(configuration: configuration),
            cookieStorage: cookieStorage
        )

        let result = try await client.createDirectory(
            kind: "remote",
            parent: "pcloud:/Fotos",
            name: "2026 Urlaub"
        )

        XCTAssertEqual(result.path, "pcloud:/Fotos/2026 Urlaub")
        let request = try XCTUnwrap(CreateDirectoryURLProtocol.request)
        XCTAssertEqual(request.httpMethod, "POST")
        XCTAssertEqual(request.url?.path, "/api/browse/directory")
        XCTAssertEqual(request.value(forHTTPHeaderField: "X-CSRF-Token"), "csrf-create-folder")
        let body = try XCTUnwrap(CreateDirectoryURLProtocol.requestBody)
        let json = try XCTUnwrap(JSONSerialization.jsonObject(with: body) as? [String: String])
        XCTAssertEqual(json, [
            "kind": "remote",
            "parent": "pcloud:/Fotos",
            "name": "2026 Urlaub"
        ])
    }

    func testCreateDirectoryExplainsMissingServerEndpoint() async throws {
        let baseURL = try XCTUnwrap(URL(string: "https://old-server.example"))
        let cookieStorage = HTTPCookieStorage.sharedCookieStorage(
            forGroupContainerIdentifier: "APIClientMissingCreateDirectoryTests-\(UUID().uuidString)"
        )
        cookieStorage.setCookie(try XCTUnwrap(cookie(
            named: APIClient.csrfCookie,
            value: "csrf-create-folder",
            domain: "old-server.example"
        )))
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [MissingCreateDirectoryURLProtocol.self]
        configuration.httpCookieStorage = cookieStorage
        let client = APIClient(
            baseURL: baseURL,
            session: URLSession(configuration: configuration),
            cookieStorage: cookieStorage
        )

        do {
            _ = try await client.createDirectory(kind: "remote", parent: "pcloud:", name: "Neu")
            XCTFail("An older server must report the unavailable feature")
        } catch let error as APIError {
            XCTAssertEqual(error, .serverFeatureUnavailable(feature: "Neue Ordner"))
        }
    }

    func testReverseProxyBasePathIsNormalizedAndKeptForEveryEndpoint() async throws {
        BasePathURLProtocol.requestURL = nil
        let normalized = try APIClient.normalizedServerURL(
            "https://backup.example.de/rclone/app///?discarded=true#fragment"
        )
        XCTAssertEqual(normalized.absoluteString, "https://backup.example.de/rclone/app")
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [BasePathURLProtocol.self]
        let client = APIClient(baseURL: normalized, session: URLSession(configuration: configuration))

        _ = try await client.getStorage(includeSizes: false, forceRefresh: false)

        XCTAssertEqual(BasePathURLProtocol.requestURL?.path, "/rclone/app/api/storage/overview")
        XCTAssertEqual(
            URLComponents(url: try XCTUnwrap(BasePathURLProtocol.requestURL), resolvingAgainstBaseURL: false)?
                .queryItems?.first(where: { $0.name == "include_remote" })?.value,
            "false"
        )
    }

    func testDeviceSessionsResponseDecodesIdleTimeoutAndCurrentFlag() throws {
        let json = Data("""
        {
          "sessions": [
            {
              "sid": "abc123",
              "device": "Sicherpfad iOS-App",
              "ip": "192.168.1.50",
              "created_at": 1730000000,
              "last_seen": 1730000600,
              "current": true
            }
          ],
          "idle_timeout_seconds": 1800,
          "session_max_age_seconds": 604800
        }
        """.utf8)
        let decoded = try JSONDecoder().decode(DeviceSessionsResponse.self, from: json)
        XCTAssertEqual(decoded.idleTimeoutSeconds, 1800)
        XCTAssertEqual(decoded.sessions.count, 1)
        XCTAssertEqual(decoded.sessions[0].device, "Sicherpfad iOS-App")
        XCTAssertTrue(decoded.sessions[0].current)
    }

    func testOverviewResponseDecodesSecurityWarningsWithBackwardCompatibleDefault() throws {
        let withWarnings = Data("""
        {
          "app": {"version": "2.5.1", "timezone": "Europe/Berlin"},
          "system": {"hostname": "srv", "platform": "Linux", "kernel": "6.8", "python": "3.12", "virtualization": "lxc", "addresses": [], "uptime_seconds": 10},
          "services": {"web": {"enabled": "enabled", "active": "active"}, "scheduler": {"enabled": "enabled", "active": "active", "configured_enabled": true}},
          "pairs": {"total": 0, "enabled": 0, "scheduled": 0, "manual": 0, "destructive": 0, "health": []},
          "jobs": {"definitions": [], "total_definitions": 0, "scheduled_definitions": 0, "stats_24h": {"total": 0, "by_status": {}, "by_kind": {}}},
          "alerts": [],
          "security_warnings": ["web.hsts_seconds ist deaktiviert"],
          "generated_at": 1730000000
        }
        """.utf8)
        let decoded = try JSONDecoder().decode(OverviewResponse.self, from: withWarnings)
        XCTAssertEqual(decoded.securityWarnings, ["web.hsts_seconds ist deaktiviert"])
    }
}

private final class LoginPersistenceSpy: SessionPersisting {
    var saveCount = 0
    var loadCount = 0
    private var savedSession: String?
    func load(for server: URL) -> [HTTPCookie] { loadCount += 1; return [] }
    func save(_ cookies: [HTTPCookie], for server: URL) {
        saveCount += 1
        savedSession = cookies.first(where: { $0.name == APIClient.sessionCookie })?.value
    }
    func save(_ cookies: [HTTPCookie], for server: URL, replacingSession expected: String?) -> Bool {
        guard savedSession == expected else { return false }
        save(cookies, for: server)
        return true
    }
    func remove(for server: URL) { savedSession = nil }
}

private final class LegacyLoginURLProtocol: URLProtocol {
    nonisolated(unsafe) static var requests: [String] = []
    nonisolated(unsafe) static var timeouts: [TimeInterval] = []
    nonisolated(unsafe) static var postBody: String?
    nonisolated(unsafe) static var cookieStorage: HTTPCookieStorage?

    static func reset(cookieStorage: HTTPCookieStorage) {
        requests = []
        timeouts = []
        postBody = nil
        self.cookieStorage = cookieStorage
    }

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        let method = request.httpMethod ?? "GET"
        let path = request.url?.path ?? ""
        Self.requests.append("\(method) \(path)")
        Self.timeouts.append(request.timeoutInterval)

        let status: Int
        let type: String
        let body: Data
        if path == "/api/auth/login" {
            status = 404
            type = "application/json"
            body = Data(#"{"detail":"Not Found"}"#.utf8)
        } else if method == "GET" {
            status = 200
            type = "text/html"
            body = Data(
                #"<form><input type="hidden" name="login_csrf" value="legacy-login-csrf-token"></form>"#.utf8
            )
        } else {
            status = 200
            type = "text/html"
            Self.postBody = Self.bodyData(from: request).flatMap { String(data: $0, encoding: .utf8) }
            if let cookie = HTTPCookie(properties: [
                .domain: request.url?.host ?? "192.168.50.10",
                .path: "/",
                .name: APIClient.sessionCookie,
                .value: "session"
            ]) {
                Self.cookieStorage?.setCookie(cookie)
            }
            body = Data("ok".utf8)
        }
        let response = HTTPURLResponse(
            url: request.url!, statusCode: status, httpVersion: nil,
            headerFields: ["Content-Type": type]
        )!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: body)
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}

    private static func bodyData(from request: URLRequest) -> Data? {
        if let body = request.httpBody {
            return body
        }
        guard let stream = request.httpBodyStream else {
            return nil
        }

        stream.open()
        defer { stream.close() }
        var body = Data()
        var buffer = [UInt8](repeating: 0, count: 1_024)
        while stream.hasBytesAvailable {
            let count = stream.read(&buffer, maxLength: buffer.count)
            guard count > 0 else { break }
            body.append(contentsOf: buffer.prefix(count))
        }
        return body
    }
}

private final class RecordingLoginURLProtocol: URLProtocol {
    nonisolated(unsafe) static var requests: [String] = []
    nonisolated(unsafe) static var timeouts: [TimeInterval] = []
    nonisolated(unsafe) static var cookieStorage: HTTPCookieStorage?

    static func reset(cookieStorage: HTTPCookieStorage) {
        requests = []
        timeouts = []
        self.cookieStorage = cookieStorage
    }

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        let method = request.httpMethod ?? "GET"
        Self.requests.append("\(method) \(request.url?.path ?? "")")
        Self.timeouts.append(request.timeoutInterval)

        let body: Data
        if method == "POST" {
            if let cookie = HTTPCookie(properties: [
                .domain: request.url?.host ?? "192.168.50.10",
                .path: "/",
                .name: APIClient.sessionCookie,
                .value: "session"
            ]) {
                Self.cookieStorage?.setCookie(cookie)
            }
            body = Data(#"{"status":"success"}"#.utf8)
        } else {
            body = Data(#"{"status":"csrf_ready","login_csrf":"native-login-csrf-token"}"#.utf8)
        }
        let response = HTTPURLResponse(
            url: request.url!, statusCode: 200, httpVersion: nil,
            headerFields: ["Content-Type": "application/json"]
        )!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: body)
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

private final class StorageTimeoutURLProtocol: URLProtocol {
    nonisolated(unsafe) static var timeout: TimeInterval?

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        Self.timeout = request.timeoutInterval
        let response = HTTPURLResponse(
            url: request.url!, statusCode: 200, httpVersion: nil,
            headerFields: ["Content-Type": "application/json"]
        )!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data(#"{"pairs":[]}"#.utf8))
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

private final class BasePathURLProtocol: URLProtocol {
    nonisolated(unsafe) static var requestURL: URL?

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        Self.requestURL = request.url
        let response = HTTPURLResponse(
            url: request.url!, statusCode: 200, httpVersion: nil,
            headerFields: ["Content-Type": "application/json"]
        )!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data(#"{"pairs":[],"measurement":{"state":"loading","total":0,"loaded":0,"failed":0,"stale":0,"measurement_error":null,"measured_at":null}}"#.utf8))
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

private final class MalformedStorageURLProtocol: URLProtocol {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        let response = HTTPURLResponse(
            url: request.url!, statusCode: 200, httpVersion: nil,
            headerFields: ["Content-Type": "application/json"]
        )!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data(#"{"pairs":"not-an-array"}"#.utf8))
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

private final class BrowseURLProtocol: URLProtocol {
    nonisolated(unsafe) static var requestURL: URL?

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        Self.requestURL = request.url
        let path = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?
            .queryItems?.first(where: { $0.name == "path" })?.value ?? ""
        let body = try! JSONSerialization.data(withJSONObject: [
            "path": path,
            "parent": "pcloud:",
            "is_root": false,
            "entries": [],
            "truncated": false
        ])
        let response = HTTPURLResponse(
            url: request.url!, statusCode: 200, httpVersion: nil,
            headerFields: ["Content-Type": "application/json"]
        )!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: body)
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

private final class CreateDirectoryURLProtocol: URLProtocol {
    nonisolated(unsafe) static var request: URLRequest?
    nonisolated(unsafe) static var requestBody: Data?

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        Self.request = request
        Self.requestBody = request.httpBody ?? request.httpBodyStream.flatMap { stream in
            stream.open()
            defer { stream.close() }
            var data = Data()
            var buffer = [UInt8](repeating: 0, count: 4096)
            while stream.hasBytesAvailable {
                let count = stream.read(&buffer, maxLength: buffer.count)
                if count <= 0 { break }
                data.append(contentsOf: buffer.prefix(count))
            }
            return data
        }
        let body = Data(#"{"ok":true,"kind":"remote","path":"pcloud:/Fotos/2026 Urlaub"}"#.utf8)
        let response = HTTPURLResponse(
            url: request.url!, statusCode: 200, httpVersion: nil,
            headerFields: ["Content-Type": "application/json"]
        )!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: body)
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

private final class MissingCreateDirectoryURLProtocol: URLProtocol {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        let body = Data(#"{"detail":"Not Found"}"#.utf8)
        let response = HTTPURLResponse(
            url: request.url!, statusCode: 404, httpVersion: nil,
            headerFields: ["Content-Type": "application/json"]
        )!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: body)
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

private final class FailingURLProtocol: URLProtocol {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        client?.urlProtocol(self, didFailWithError: URLError(.cannotConnectToHost))
    }

    override func stopLoading() {}
}

private final class PartialLogoutURLProtocol: URLProtocol {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        let body = Data(#"{"ok":false,"partial":true,"global_revocation":false,"local_session_cleared":true,"detail":"Andere Sitzungen bleiben möglicherweise aktiv."}"#.utf8)
        let response = HTTPURLResponse(
            url: request.url!,
            statusCode: 503,
            httpVersion: nil,
            headerFields: ["Content-Type": "application/json"]
        )!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: body)
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

private final class ConfigErrorURLProtocol: URLProtocol {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        let host = request.url?.host ?? ""
        let response: (Int, String)
        switch host {
        case "conflict.example":
            response = (409, #"{"detail":{"message":"Parallel geändert","reload_required":true,"current_revision":"r2"}}"#)
        case "revision.example":
            response = (428, #"{"detail":{"message":"Revision fehlt","reload_required":true,"current_revision":"r2"}}"#)
        case "password.example":
            response = (403, #"{"detail":{"message":"Passwort nötig","reauth_required":true}}"#)
        default:
            response = (422, #"{"detail":{"message":"Ungültig","errors":["Name fehlt"]}}"#)
        }
        let http = HTTPURLResponse(
            url: request.url!,
            statusCode: response.0,
            httpVersion: nil,
            headerFields: ["Content-Type": "application/json"]
        )!
        client?.urlProtocol(self, didReceive: http, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data(response.1.utf8))
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

private final class OperationErrorURLProtocol: URLProtocol {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        let path = request.url?.path ?? ""
        let response: (Int, String) = path.hasSuffix("/filter-file")
            ? (409, #"{"detail":{"message":"Filter parallel geändert","reload_required":true,"current_revision":"new"}}"#)
            : (403, #"{"detail":"Aktuelles Passwort falsch"}"#)
        let http = HTTPURLResponse(
            url: request.url!, statusCode: response.0, httpVersion: nil,
            headerFields: ["Content-Type": "application/json"]
        )!
        client?.urlProtocol(self, didReceive: http, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data(response.1.utf8))
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

private final class RunAllURLProtocol: URLProtocol {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        let components = request.url.flatMap { URLComponents(url: $0, resolvingAgainstBaseURL: false) }
        let valid = request.httpMethod == "POST"
            && request.url?.path == "/api/jobs/definitions/run-all"
            && components?.queryItems?.first(where: { $0.name == "dry_run" })?.value == "false"
        let status = valid ? 200 : 404
        let body = Data((valid ? #"{"ok":true,"job_id":91,"started_definitions":[{"definition_id":"daily","definition_name":"Täglich","state":"started","job_id":91}],"queued_definitions":[{"definition_id":"weekly","definition_name":"Wöchentlich","state":"queued","job_id":null}],"failed_definitions":[],"definitions":[{"definition_id":"daily","definition_name":"Täglich","state":"started","job_id":91},{"definition_id":"weekly","definition_name":"Wöchentlich","state":"queued","job_id":null}]}"# : #"{"detail":"wrong route"}"#).utf8)
        let response = HTTPURLResponse(
            url: request.url!, statusCode: status, httpVersion: nil,
            headerFields: ["Content-Type": "application/json"]
        )!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: body)
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

private final class RetryJobURLProtocol: URLProtocol {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        let components = request.url.flatMap { URLComponents(url: $0, resolvingAgainstBaseURL: false) }
        let valid = request.httpMethod == "POST"
            && request.url?.path == "/api/jobs/42/retry"
            && components?.queryItems?.first(where: { $0.name == "dry_run" })?.value == "false"
        let status = valid ? 200 : 404
        let body = Data((valid ? #"{"ok":true,"job_id":43}"# : #"{"detail":"wrong route"}"#).utf8)
        let response = HTTPURLResponse(
            url: request.url!, statusCode: status, httpVersion: nil,
            headerFields: ["Content-Type": "application/json"]
        )!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: body)
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}
