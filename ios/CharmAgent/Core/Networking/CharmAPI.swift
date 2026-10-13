import Foundation
import Security

enum CharmDebugValue: Encodable, Sendable {
    case number(Int), text(String), flag(Bool)
    func encode(to encoder: Encoder) throws {
        var value = encoder.singleValueContainer()
        switch self {
        case .number(let item): try value.encode(item)
        case .text(let item): try value.encode(item)
        case .flag(let item): try value.encode(item)
        }
    }
}

private struct CharmDebugEvent: Encodable, Sendable {
    let localID = UUID()
    let component: String
    let stage: String
    let code: String
    let duration_ms: Int?
    let details: [String: CharmDebugValue]
    private enum CodingKeys: String, CodingKey { case component, stage, code, duration_ms, details }
}

struct LocalVoiceCredentials: Sendable {
    let url: URL
    let token: String
    let room: String
}

struct MatterAgentCommand: Sendable {
    let id: UUID
    let nodeID: UInt64
    let endpoint: UInt16
    let action: String
    let value: Int
}

struct CharmAutomationEvent: Sendable {
    let id: UUID
    let title: String
    let notificationScheduled: Bool
    let outcome: String
}

enum CharmError: LocalizedError {
    case message(String)
    case serverSignOutUnconfirmed

    var errorDescription: String? {
        switch self {
        case .message(let value): value
        case .serverSignOutUnconfirmed:
            "Signed out on this device. Server sign-out could not be confirmed."
        }
    }
}

private final class NoRedirects: NSObject, URLSessionTaskDelegate {
    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

private struct SavedSession: Codable {
    let token: String
    let email: String
    let expiresAt: Date
    let refreshToken: String?
    let refreshExpiresAt: Date?
    let matterControllerToken: String?
}

enum CharmServer: String, CaseIterable {
    case charmAccount, local

    static let preferenceKey = "charm.app.server"

    static var selected: CharmServer {
        .charmAccount
    }

    var origin: URL {
        if self == .charmAccount { return URL(string: "https://charmtechnology.net")! }
        #if DEBUG
        if let value = Bundle.main.object(forInfoDictionaryKey: "CharmDebugAPIOrigin") as? String,
           let url = URL(string: value), url.scheme == "http", url.host != nil {
            return url
        }
        #endif
        return URL(string: "https://charmtechnology.net")!
    }
}

private struct SessionKeychain {
    let service: String

    private var query: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: service,
         kSecAttrAccount as String: "django-session"]
    }

    private func matterQuery(email: String, installation: String) -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: service,
         kSecAttrAccount as String: "matter-controller:\(email.lowercased()):\(installation)"]
    }

    func loadMatterToken(email: String, installation: String) throws -> String? {
        var request = matterQuery(email: email, installation: installation)
        request[kSecReturnData as String] = true
        request[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: CFTypeRef?
        let status = SecItemCopyMatching(request as CFDictionary, &result)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess, let data = result as? Data,
              let token = String(data: data, encoding: .utf8) else {
            throw CharmError.message("Could not read the saved Matter controller credential.")
        }
        return token
    }

    func saveMatterToken(email: String, installation: String, token: String) throws {
        let query = matterQuery(email: email, installation: installation)
        let data = Data(token.utf8)
        let status = SecItemUpdate(query as CFDictionary,
                                   [kSecValueData as String: data] as CFDictionary)
        if status == errSecSuccess { return }
        guard status == errSecItemNotFound else {
            throw CharmError.message("Could not securely save the Matter controller credential.")
        }
        var request = query
        request[kSecValueData as String] = data
        request[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        guard SecItemAdd(request as CFDictionary, nil) == errSecSuccess else {
            throw CharmError.message("Could not securely save the Matter controller credential.")
        }
    }

    func preserveMatterTokenFromSession(installation: String) throws {
        guard let saved = try load(), let token = saved.matterControllerToken else { return }
        if try loadMatterToken(email: saved.email, installation: installation) == nil {
            try saveMatterToken(email: saved.email, installation: installation, token: token)
        }
    }

    func load() throws -> SavedSession? {
        var request = query
        request[kSecReturnData as String] = true
        request[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: CFTypeRef?
        let status = SecItemCopyMatching(request as CFDictionary, &result)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess, let data = result as? Data else {
            throw CharmError.message("Could not read your saved session. Please try again.")
        }
        guard let saved = try? JSONDecoder().decode(SavedSession.self, from: data) else {
            try clear()
            return nil
        }
        return saved
    }

    func save(_ session: SavedSession) throws {
        let data = try JSONEncoder().encode(session)
        let status = SecItemUpdate(query as CFDictionary,
                                   [kSecValueData as String: data] as CFDictionary)
        if status == errSecSuccess { return }
        guard status == errSecItemNotFound else {
            throw CharmError.message("Could not securely save your session.")
        }
        var request = query
        request[kSecValueData as String] = data
        request[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        guard SecItemAdd(request as CFDictionary, nil) == errSecSuccess else {
            throw CharmError.message("Could not securely save your session.")
        }
    }

    func clear() throws {
        let status = SecItemDelete(query as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw CharmError.message("Could not clear your saved session.")
        }
    }
}

/// Keep request cookies in memory; persist only the authenticated session in Keychain.
actor CharmAPI: ControlledVoiceService {
    static var defaultOrigin: URL {
        CharmServer.selected.origin
    }
    private var origin: URL
    private let session: URLSession
    private let redirectDelegate = NoRedirects()
    private var cookies: [String: HTTPCookie] = [:]
    private var authenticated = false
    private var signingOut = false
    private var signOutRequested = false
    private var authEpoch = 0
    private var cookieGeneration = 0
    private var sessionKeychain: SessionKeychain?
    private var accountEmail = ""
    private var refreshToken: String?
    private var refreshExpiresAt: Date?
    private var matterControllerToken: String?
    private var renewalTask: Task<Bool, Error>?
    private var renewalTaskOwner: UUID?
    private var controllerRegistrationTask: Task<Bool, Error>?
    private var controllerRegistrationGeneration = 0
    private var signOutPendingKey: String
    private let customOrigin: Bool
    private var debugEnabled = false
    private var debugExpiresAt: Date?
    private var debugEvents = [CharmDebugEvent]()
    private var debugUploadTask: Task<Void, Never>?
    private var debugUploadFailures = 0
    private var debugGeneration = 0

    init(origin requestedOrigin: URL? = nil,
         configuration: URLSessionConfiguration = .ephemeral) {
        let origin = requestedOrigin ?? CharmAPI.defaultOrigin
        customOrigin = requestedOrigin != nil
        self.origin = origin
        signOutPendingKey = "net.charmtechnology.homeagent.\(origin.host ?? "local").sign-out-pending"
        if origin.scheme == "https", let host = origin.host {
            sessionKeychain = SessionKeychain(
                service: "net.charmtechnology.homeagent.\(host)"
            )
        } else {
            sessionKeychain = nil
        }
        #if DEBUG
        if origin.absoluteString == "http://127.0.0.1:19084",
           ProcessInfo.processInfo.arguments.contains("--charm-preview-home-assistant-network") {
            // Dummy simulator credentials still exercise the real Keychain
            // lifecycle, isolated from every production account and server.
            sessionKeychain = SessionKeychain(service: "net.charmtechnology.homeagent.simulator-ha-fixture")
        }
        #endif
        configuration.httpShouldSetCookies = false
        configuration.httpCookieStorage = nil
        configuration.timeoutIntervalForRequest = 35
        // The server permits a reply to stream for up to three minutes.
        configuration.timeoutIntervalForResource = 300
        session = URLSession(configuration: configuration)
    }

    func selectServer(_ server: CharmServer) {
        guard !customOrigin else { return }
        let selectedOrigin = server.origin
        guard selectedOrigin != origin else { return }
        stopDiagnostics()
        authEpoch += 1
        cookieGeneration += 1
        renewalTask?.cancel()
        renewalTask = nil
        renewalTaskOwner = nil
        controllerRegistrationTask?.cancel()
        controllerRegistrationTask = nil
        cookies.removeAll()
        authenticated = false
        signingOut = false
        signOutRequested = false
        refreshToken = nil
        refreshExpiresAt = nil
        matterControllerToken = nil
        accountEmail = ""
        origin = selectedOrigin
        signOutPendingKey = "net.charmtechnology.homeagent.\(origin.host ?? "local").sign-out-pending"
        sessionKeychain = origin.scheme == "https" && origin.host != nil
            ? SessionKeychain(service: "net.charmtechnology.homeagent.\(origin.host!)") : nil
    }

    private func url(_ path: String) throws -> URL {
        guard path.hasPrefix("/"),
              !path.hasPrefix("//"),
              let value = URL(string: path, relativeTo: origin)?.absoluteURL,
              value.host == origin.host else {
            throw CharmError.message("Invalid server address.")
        }
        return value
    }

    private func request(_ method: String, _ path: String,
                         body: Data? = nil, type: String? = nil,
                         accept: String = "application/json") throws -> URLRequest {
        var value = URLRequest(url: try url(path))
        value.httpMethod = method
        value.httpBody = body
        value.setValue(accept, forHTTPHeaderField: "Accept")
        value.setValue(origin.absoluteString, forHTTPHeaderField: "Origin")
        value.setValue("no-store", forHTTPHeaderField: "Cache-Control")
        if path.contains("/debug/events/") { value.timeoutInterval = 3 }
        if path.hasPrefix("/design-preview/charm/home-assistant/"),
           path.hasSuffix("/poll/") || path.contains("/commands/") {
            // Control coordination should fail promptly on an unreachable
            // cloud route. A lost start grant is never retried by the bridge;
            // receipt posts are idempotent and may be retried separately.
            value.timeoutInterval = 3
        }
        if let type { value.setValue(type, forHTTPHeaderField: "Content-Type") }
        if (path.hasPrefix("/design-preview/charm/devices/") ||
            path.hasPrefix("/design-preview/charm/home-assistant/") ||
            path.hasPrefix("/design-preview/charm/debug/")),
           let matterControllerToken {
            value.setValue(matterControllerToken, forHTTPHeaderField: "X-Charm-Matter-Token")
        }
        if !cookies.isEmpty {
            let fields = HTTPCookie.requestHeaderFields(with: Array(cookies.values))
            value.setValue(fields["Cookie"], forHTTPHeaderField: "Cookie")
        }
        if ["POST", "PUT", "PATCH", "DELETE"].contains(method),
           let token = cookies["csrftoken"]?.value {
            value.setValue(token, forHTTPHeaderField: "X-CSRFToken")
        }
        return value
    }

    private func remember(_ response: HTTPURLResponse, for url: URL) {
        let headers = response.allHeaderFields.reduce(into: [String: String]()) {
            $0[String(describing: $1.key)] = String(describing: $1.value)
        }
        var sessionChanged = false
        var sessionDeleted = false
        for cookie in HTTPCookie.cookies(withResponseHeaderFields: headers, for: url) {
            if cookie.name == "sessionid" { sessionChanged = true }
            if cookie.expiresDate.map({ $0 <= Date() }) == true {
                cookies.removeValue(forKey: cookie.name)
                if cookie.name == "sessionid" { sessionDeleted = true }
            } else {
                cookies[cookie.name] = cookie
            }
        }
        // Django may rotate the session cookie. Keep the saved value in sync
        // only after authentication has been established.
        if authenticated, !signingOut, !signOutRequested, sessionDeleted {
            if let refreshToken, let refreshExpiresAt, refreshExpiresAt > Date() {
                try? sessionKeychain?.save(SavedSession(
                    token: "", email: accountEmail, expiresAt: .distantPast,
                    refreshToken: refreshToken, refreshExpiresAt: refreshExpiresAt,
                    matterControllerToken: matterControllerToken
                ))
            } else {
                try? sessionKeychain?.clear()
            }
        } else if authenticated, !signingOut, !signOutRequested, sessionChanged,
           let cookie = cookies["sessionid"],
           let expires = cookie.expiresDate, expires > Date() {
            try? sessionKeychain?.save(SavedSession(
                token: cookie.value, email: accountEmail, expiresAt: expires,
                refreshToken: refreshToken, refreshExpiresAt: refreshExpiresAt,
                matterControllerToken: matterControllerToken
            ))
        }
    }

    private func date(_ value: Any?) -> Date? {
        guard let text = value as? String else { return nil }
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let result = formatter.date(from: text) { return result }
        formatter.formatOptions = [.withInternetDateTime]
        return formatter.date(from: text)
    }

    private func saveSession(email: String) throws {
        guard let cookie = cookies["sessionid"],
              let expires = cookie.expiresDate, expires > Date() else {
            throw CharmError.message("The server did not provide a valid session.")
        }
        try sessionKeychain?.save(SavedSession(
            token: cookie.value, email: email, expiresAt: expires,
            refreshToken: refreshToken, refreshExpiresAt: refreshExpiresAt,
            matterControllerToken: matterControllerToken
        ))
        if let matterControllerToken {
            try sessionKeychain?.saveMatterToken(
                email: email, installation: matterInstallationID, token: matterControllerToken
            )
        }
    }

    private func acceptMobileCredential(_ data: Data, email: String) throws {
        guard let payload = object(data),
              let token = payload["refresh_token"] as? String,
              !token.isEmpty,
              let expires = date(payload["expires_at"]), expires > Date() else {
            throw CharmError.message("The server did not provide a valid device session.")
        }
        refreshToken = token
        refreshExpiresAt = expires
        if let controller = payload["matter_controller_token"] as? String {
            matterControllerToken = controller
        }
        if !signOutRequested { try saveSession(email: email) }
    }

    private func registerDevice(email: String, requireRegistered: Bool = false) async throws {
        let installation = matterInstallationID
        var controllerToken = try sessionKeychain?.loadMatterToken(
            email: email, installation: installation
        ) ?? matterControllerToken
        if controllerToken == nil {
            var bytes = [UInt8](repeating: 0, count: 48)
            guard SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes) == errSecSuccess else {
                throw CharmError.message("Could not create a secure Matter controller credential.")
            }
            controllerToken = Data(bytes).base64EncodedString()
                .replacingOccurrences(of: "+", with: "-")
                .replacingOccurrences(of: "/", with: "_")
                .trimmingCharacters(in: CharacterSet(charactersIn: "="))
        }
        guard let controllerToken else {
            throw CharmError.message("Could not create a secure Matter controller credential.")
        }
        // Save before the network request: a lost success response must not
        // strand a paired installation without its controller secret.
        try sessionKeychain?.saveMatterToken(
            email: email, installation: installation, token: controllerToken
        )
        matterControllerToken = controllerToken
        var body = ["matter_installation_id": installation]
        body["matter_controller_token"] = controllerToken
        let (status, data) = try await send(
            "POST", "/account/mobile-session/",
            body: try JSONSerialization.data(withJSONObject: body), type: "application/json"
        )
        if status == 201 {
            if let controller = object(data)?["matter_controller_token"] as? String {
                try sessionKeychain?.saveMatterToken(
                    email: email, installation: installation, token: controller
                )
            }
            try acceptMobileCredential(data, email: email)
        } else if status == 404 && !requireRegistered {
            // An older backend still allows the existing Django session.
            try saveSession(email: email)
        } else {
            if requireRegistered {
                throw controllerSignInNeeded
            }
            throw CharmError.message("Could not set up secure device sign-in.")
        }
    }

    private var controllerSignInNeeded: CharmError {
        .message("Could not authenticate this phone. Sign out of Charm, sign in again, then reconnect Home Assistant.")
    }

    private func repairMobileControllerRegistration(rejectedGeneration: Int) async throws {
        let expectedEpoch = authEpoch
        guard authenticated, !signingOut, !signOutRequested, !accountEmail.isEmpty else {
            throw controllerSignInNeeded
        }
        if controllerRegistrationGeneration != rejectedGeneration { return }
        if let controllerRegistrationTask {
            _ = try await controllerRegistrationTask.value
            guard authEpoch == expectedEpoch, !signOutRequested else { throw signInNeeded }
            return
        }
        let email = accountEmail
        // Publish before the CSRF request so overlapping setup rejections share
        // the entire repair, including its asynchronous preparation.
        let task = Task {
            try await self.performControllerRegistrationRepair(email: email, expectedEpoch: expectedEpoch)
            return true
        }
        controllerRegistrationTask = task
        defer {
            if authEpoch == expectedEpoch { controllerRegistrationTask = nil }
        }
        _ = try await task.value
        guard authEpoch == expectedEpoch, authenticated, !signOutRequested else { throw signInNeeded }
    }

    private func performControllerRegistrationRepair(email: String, expectedEpoch: Int) async throws {
        try await waitForSessionRenewal(for: "/design-preview/charm/")
        let (status, _) = try await send("GET", "/design-preview/charm/")
        guard authEpoch == expectedEpoch, authenticated, !signOutRequested,
              status == 200, cookies["csrftoken"] != nil else {
            throw controllerSignInNeeded
        }
        // Join a refresh that began while the CSRF request was in flight.
        // The registration exchange must never rotate credentials alongside it.
        try await waitForSessionRenewal(for: "/design-preview/charm/")
        guard authEpoch == expectedEpoch, !signOutRequested else { throw signInNeeded }
        // Existing protected-request and logout gates also cover this exchange.
        // Publish the renewal gate only after CSRF preparation, avoiding a
        // protected request waiting on the task that is making that request.
        let owner = UUID()
        renewalTaskOwner = owner
        renewalTask = controllerRegistrationTask
        defer {
            if renewalTaskOwner == owner {
                renewalTask = nil
                renewalTaskOwner = nil
            }
        }
        try await registerDevice(email: email, requireRegistered: true)
        controllerRegistrationGeneration += 1
    }

    private func renewSession(email: String) async throws -> Bool {
        let expectedEpoch = authEpoch
        if let renewalTask {
            let renewed = try await renewalTask.value
            guard authEpoch == expectedEpoch, !signOutRequested else { throw signInNeeded }
            return renewed
        }
        let task = Task { try await self.performRenewSession(email: email) }
        let owner = UUID()
        renewalTaskOwner = owner
        renewalTask = task
        defer {
            if renewalTaskOwner == owner {
                renewalTask = nil
                renewalTaskOwner = nil
            }
        }
        let renewed = try await task.value
        guard authEpoch == expectedEpoch, !signOutRequested else { throw signInNeeded }
        return renewed
    }

    private func performRenewSession(email: String) async throws -> Bool {
        if signOutRequested { return false }
        guard let token = refreshToken,
              let expires = refreshExpiresAt, expires > Date() else { return false }
        let previousCookies = cookies
        let wasAuthenticated = authenticated
        let expectedEpoch = authEpoch
        var restorePreviousSession = true
        defer {
            // A timeout or server error does not mean the user signed out.
            // Keep the current access cookie usable until a later retry.
            if restorePreviousSession && !signOutRequested && authEpoch == expectedEpoch {
                cookies = previousCookies
                authenticated = wasAuthenticated
            }
        }
        cookieGeneration += 1 // Older in-flight responses must not restore an old cookie.
        cookies.removeAll()
        authenticated = false
        let body = try JSONSerialization.data(withJSONObject: ["refresh_token": token])
        let (status, data) = try await send(
            "POST", "/account/mobile-session/refresh/",
            body: body, type: "application/json"
        )
        if status == 401 {
            restorePreviousSession = false
            refreshToken = nil
            refreshExpiresAt = nil
            matterControllerToken = nil
            try sessionKeychain?.clear()
            return false
        }
        guard status == 200 else {
            throw CharmError.message("The server could not renew your session. Try again.")
        }
        // Persist the new one-time secret before another request. A failed
        // connection after rotation must not strand the device on an old token.
        restorePreviousSession = false
        do {
            try acceptMobileCredential(data, email: email)
        } catch {
            // The old one-time token was consumed. Never load it from
            // Keychain on the next launch or retry it and revoke the family.
            cookies.removeAll()
            refreshToken = nil
            refreshExpiresAt = nil
            matterControllerToken = nil
            try? sessionKeychain?.clear()
            throw error
        }
        accountEmail = email
        authenticated = true
        return true
    }

    func restoreSession() async throws -> String? {
        guard let sessionKeychain else { return nil }
        if UserDefaults.standard.bool(forKey: signOutPendingKey) {
            // Never resurrect credentials after a sign-out, even if the
            // previous Keychain delete failed while the device was locked.
            try sessionKeychain.preserveMatterTokenFromSession(installation: matterInstallationID)
            try sessionKeychain.clear()
            return nil
        }
        guard let saved = try sessionKeychain.load() else { return nil }
        if let legacyToken = saved.matterControllerToken,
           try sessionKeychain.loadMatterToken(
               email: saved.email, installation: matterInstallationID
           ) == nil {
            try sessionKeychain.saveMatterToken(
                email: saved.email, installation: matterInstallationID, token: legacyToken
            )
        }
        guard saved.expiresAt > Date() ||
                (saved.refreshExpiresAt ?? .distantPast) > Date() else {
            try sessionKeychain.clear()
            return nil
        }
        refreshToken = saved.refreshToken
        refreshExpiresAt = saved.refreshExpiresAt
        matterControllerToken = try sessionKeychain.loadMatterToken(
            email: saved.email, installation: matterInstallationID
        ) ?? saved.matterControllerToken
        accountEmail = saved.email
        cookies.removeAll()
        if saved.expiresAt > Date(), !saved.token.isEmpty,
           let cookie = HTTPCookie(properties: [
               .domain: origin.host!, .path: "/", .name: "sessionid",
               .value: saved.token, .secure: "TRUE", .expires: saved.expiresAt,
           ]) {
            cookies["sessionid"] = cookie
        }
        authEpoch += 1
        authenticated = false
        if cookies["sessionid"] == nil {
            guard try await renewSession(email: saved.email) else { return nil }
        }
        let (status, data) = try await send("GET", "/design-preview/charm/voice/usage/")
        if status != 200 || !(object(data)?["allowance"] is [String: Any]) {
            guard [302, 303, 401, 403, 404].contains(status) else {
                throw CharmError.message("The server could not check your session. Try again.")
            }
            guard try await renewSession(email: saved.email) else {
                cookies.removeAll()
                try sessionKeychain.clear()
                return nil
            }
            let (retryStatus, retryData) = try await send(
                "GET", "/design-preview/charm/voice/usage/"
            )
            guard retryStatus == 200,
                  object(retryData)?["allowance"] is [String: Any] else {
                throw CharmError.message("Could not confirm your renewed session. Try again.")
            }
        }
        authenticated = true
        if refreshToken == nil || matterControllerToken == nil {
            // Upgrade an already signed-in installation without asking the
            // user to enter their password again after the backend rollout.
            _ = try? await send("GET", "/design-preview/charm/")
            if cookies["csrftoken"] != nil {
                try? await registerDevice(email: saved.email)
            }
        }
        try saveSession(email: saved.email)
        return saved.email
    }

    private var signInNeeded: CharmError {
        .message("Could not refresh your secure session. Please sign in again.")
    }

    private func waitForSessionRenewal(for path: String) async throws {
        guard path.hasPrefix("/design-preview/charm/") ||
                path.hasPrefix("/ar/design-preview/charm/"),
              let renewalTask else { return }
        let expectedEpoch = authEpoch
        // Actors can accept another request while refresh is suspended on the
        // network. Wait before inspecting its temporarily empty cookie jar.
        let renewed = try await renewalTask.value
        guard renewed, authenticated, !signOutRequested,
              authEpoch == expectedEpoch else { throw signInNeeded }
    }

    private func canRecoverCSRF(_ method: String, _ path: String) -> Bool {
        guard authenticated,
              ["POST", "PUT", "PATCH", "DELETE"].contains(method) else { return false }
        if signingOut { return method == "POST" && path == "/account/logout/" }
        return path.hasPrefix("/design-preview/charm/") ||
            path.hasPrefix("/ar/design-preview/charm/")
    }

    private func canRenewAfterAccessRejection(_ status: Int, _ path: String) -> Bool {
        guard authenticated, !signingOut, !signOutRequested,
              refreshToken != nil,
              path.hasPrefix("/design-preview/charm/") ||
                  path.hasPrefix("/ar/design-preview/charm/") else { return false }
        if [302, 303, 401].contains(status) { return true }
        // The private Django workspace deliberately returns 404 for an
        // unauthenticated request. Restrict that recovery to fixed endpoints:
        // an individual conversation may genuinely have been deleted.
        guard status == 404 else { return false }
        let endpoint = path.hasPrefix("/ar/") ? String(path.dropFirst(3)) : path
        return ["/design-preview/charm/",
                "/design-preview/charm/voice/usage/",
                "/design-preview/charm/voice/history/",
                "/design-preview/charm/usage/",
                "/design-preview/charm/voice/sessions/",
                "/design-preview/charm/conversations/"].contains(endpoint)
    }

    private func isCSRFRejection(_ response: HTTPURLResponse) -> Bool {
        // Django's CSRF middleware returns an HTML 403. Preserve JSON 403s
        // from application views, which can explain quota or access failures.
        response.statusCode == 403 &&
            !(response.value(forHTTPHeaderField: "Content-Type") ?? "")
                .lowercased().contains("json")
    }

    private func waitForRenewalAfterRejection(
        _ response: HTTPURLResponse, path: String,
        expectedEpoch: Int, expectedCookieGeneration: Int
    ) async throws -> Bool {
        guard path.hasPrefix("/design-preview/charm/") ||
                path.hasPrefix("/ar/design-preview/charm/"),
              renewalTask != nil,
              [302, 303, 401, 404].contains(response.statusCode) ||
                isCSRFRejection(response) else { return false }
        // This request may have started before another request began refresh.
        // Join that rotation before interpreting its old-cookie rejection.
        // Successful mutations must never be replayed by this recovery path.
        try await waitForSessionRenewal(for: path)
        guard authEpoch == expectedEpoch else { throw signInNeeded }
        return cookieGeneration != expectedCookieGeneration
    }

    private func refreshCSRF(authEpoch expectedEpoch: Int) async throws {
        guard authenticated, authEpoch == expectedEpoch else { throw signInNeeded }
        // The protected workspace sets the CSRF cookie without mutating data.
        do {
            let (status, _) = try await send("GET", "/design-preview/charm/")
            guard authenticated, authEpoch == expectedEpoch,
                  status == 200, cookies["csrftoken"] != nil else {
                throw signInNeeded
            }
        } catch {
            throw signInNeeded
        }
    }

    private func send(_ method: String, _ path: String,
                      body: Data? = nil, type: String? = nil,
                      expectedAuthEpoch: Int? = nil) async throws -> (Int, Data) {
        try await waitForSessionRenewal(for: path)
        if let expectedAuthEpoch {
            guard authEpoch == expectedAuthEpoch, !signingOut, !signOutRequested else { throw signInNeeded }
        }
        if authenticated, !signingOut,
           (path.hasPrefix("/design-preview/charm/") ||
            path.hasPrefix("/ar/design-preview/charm/")),
           let refreshToken, !refreshToken.isEmpty,
           cookies["sessionid"]?.expiresDate.map({ $0 <= Date().addingTimeInterval(120) }) ?? true {
            guard try await renewSession(email: accountEmail) else { throw signInNeeded }
        }
        let recoveryAllowed = canRecoverCSRF(method, path)
        let expectedEpoch = authEpoch
        var retriedAfterCSRF = false
        var retriedAfterAuth = false
        for _ in 0..<3 {
            guard authEpoch == expectedEpoch else { throw signInNeeded }
            if expectedAuthEpoch != nil, signingOut || signOutRequested { throw signInNeeded }
            let expectedCookieGeneration = cookieGeneration
            let value = try request(method, path, body: body, type: type)
            let requestStarted = ProcessInfo.processInfo.systemUptime
            let data: Data
            let response: URLResponse
            do {
                (data, response) = try await session.data(for: value, delegate: redirectDelegate)
            } catch {
                if authEpoch == expectedEpoch, !path.contains("/debug/") {
                    recordDiagnostic("network", "failed", code: "transport_failed",
                        durationMS: Int((ProcessInfo.processInfo.systemUptime - requestStarted) * 1000),
                        details: ["route": .text(Self.debugRoute(path)), "method": .text(method),
                                  "error_code": .number((error as NSError).code)])
                }
                throw error
            }
            guard let http = response as? HTTPURLResponse else {
                throw CharmError.message("The server did not respond.")
            }
            guard authEpoch == expectedEpoch else { throw signInNeeded }
            if !path.contains("/debug/") {
                recordDiagnostic("network", http.statusCode < 400 ? "completed" : "failed",
                    code: http.statusCode < 400 ? "" : "http_error",
                    durationMS: Int((ProcessInfo.processInfo.systemUptime - requestStarted) * 1000),
                    details: ["route": .text(Self.debugRoute(path)), "method": .text(method),
                              "status_code": .number(http.statusCode)])
            }
            if cookieGeneration == expectedCookieGeneration {
                remember(http, for: value.url!)
            }
            if !retriedAfterAuth, try await waitForRenewalAfterRejection(
                http, path: path, expectedEpoch: expectedEpoch,
                expectedCookieGeneration: expectedCookieGeneration
            ) {
                retriedAfterAuth = true
                continue
            }
            if isCSRFRejection(http), recoveryAllowed, !retriedAfterCSRF {
                try await refreshCSRF(authEpoch: expectedEpoch)
                retriedAfterCSRF = true
                continue
            }
            if isCSRFRejection(http), recoveryAllowed { throw signInNeeded }
            if canRenewAfterAccessRejection(http.statusCode, path), !retriedAfterAuth {
                // Another request may already have rotated the shared cookie
                // while this response was in flight.
                if cookieGeneration == expectedCookieGeneration {
                    guard try await renewSession(email: accountEmail) else { throw signInNeeded }
                }
                retriedAfterAuth = true
                continue
            }
            if !retriedAfterAuth, http.statusCode == 404, authenticated,
               refreshToken != nil,
               path.hasPrefix("/design-preview/charm/") ||
                   path.hasPrefix("/ar/design-preview/charm/") {
                if cookieGeneration != expectedCookieGeneration {
                    retriedAfterAuth = true
                    continue
                }
                let beforeProbe = cookieGeneration
                let (probeStatus, _) = try await send(
                    "GET", "/design-preview/charm/voice/usage/"
                )
                if probeStatus == 200, cookieGeneration != beforeProbe {
                    retriedAfterAuth = true
                    continue
                }
            }
            return (http.statusCode, data)
        }
        throw signInNeeded
    }

    private func object(_ data: Data) -> [String: Any]? {
        (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
    }

    private func form(_ fields: [String: String]) -> Data {
        var components = URLComponents()
        components.queryItems = fields.map { URLQueryItem(name: $0.key, value: $0.value) }
        // URL query syntax permits literal '+', but HTML form decoders treat
        // it as a space. Preserve plus signs in credentials and chat messages.
        return Data((components.percentEncodedQuery ?? "")
            .replacingOccurrences(of: "+", with: "%2B").utf8)
    }

    func login(email: String, password: String) async throws {
        stopDiagnostics()
        try sessionKeychain?.preserveMatterTokenFromSession(installation: matterInstallationID)
        authEpoch += 1
        renewalTask?.cancel()
        renewalTask = nil
        renewalTaskOwner = nil
        controllerRegistrationTask?.cancel()
        controllerRegistrationTask = nil
        authenticated = false
        signingOut = false
        signOutRequested = false
        cookies.removeAll()
        accountEmail = ""
        refreshToken = nil
        refreshExpiresAt = nil
        matterControllerToken = nil
        try sessionKeychain?.clear()
        _ = try await send("GET", "/account/login/")
        guard cookies["csrftoken"] != nil else {
            throw CharmError.message("Unable to start secure sign-in.")
        }
        let (status, _) = try await send(
            "POST", "/account/login/",
            body: form([
                "username": email.trimmingCharacters(in: .whitespacesAndNewlines),
                "password": password,
                "next": "/design-preview/charm/",
            ]),
            type: "application/x-www-form-urlencoded"
        )
        guard status == 302 || status == 303 else {
            cookies.removeAll()
            if status == 429 { throw CharmError.message("Too many attempts. Try again later.") }
            if status == 200 { throw CharmError.message("Incorrect email or password.") }
            throw CharmError.message("Sign-in failed. Please try again.")
        }
        let (usageStatus, usageData) = try await send(
            "GET", "/design-preview/charm/voice/usage/"
        )
        guard usageStatus == 200, object(usageData)?["allowance"] is [String: Any] else {
            cookies.removeAll()
            throw CharmError.message("Confirm your account email to access Home Agent.")
        }
        let normalizedEmail = email.trimmingCharacters(in: .whitespacesAndNewlines)
        do {
            try await registerDevice(email: normalizedEmail)
        } catch {
            cookies.removeAll()
            throw error
        }
        accountEmail = normalizedEmail
        authenticated = true
        UserDefaults.standard.removeObject(forKey: signOutPendingKey)
    }

    func signUp(first: String, last: String, email: String,
                password: String, confirmation: String) async throws {
        try sessionKeychain?.preserveMatterTokenFromSession(installation: matterInstallationID)
        authEpoch += 1
        renewalTask?.cancel()
        renewalTask = nil
        renewalTaskOwner = nil
        controllerRegistrationTask?.cancel()
        controllerRegistrationTask = nil
        authenticated = false
        signingOut = false
        signOutRequested = false
        cookies.removeAll()
        accountEmail = ""
        refreshToken = nil
        refreshExpiresAt = nil
        matterControllerToken = nil
        try sessionKeychain?.clear()
        _ = try await send("GET", "/account/signup/")
        guard cookies["csrftoken"] != nil else {
            throw CharmError.message("Unable to start secure registration.")
        }
        let (status, data) = try await send(
            "POST", "/account/signup/",
            body: form([
                "first_name": first.trimmingCharacters(in: .whitespacesAndNewlines),
                "last_name": last.trimmingCharacters(in: .whitespacesAndNewlines),
                "email": email.trimmingCharacters(in: .whitespacesAndNewlines),
                "password1": password,
                "password2": confirmation,
            ]),
            type: "application/x-www-form-urlencoded"
        )
        if status == 201, object(data)?["verification_required"] as? Bool == true { return }
        if status == 429 { throw CharmError.message("Too many sign-up attempts. Try later.") }
        if let errors = object(data)?["errors"] as? [String: [String]] {
            let text = errors.values.flatMap { $0 }.joined(separator: "\n")
            if !text.isEmpty { throw CharmError.message(text) }
        }
        throw CharmError.message("Could not create your account.")
    }

    func logout() async throws {
        stopDiagnostics()
        guard !signingOut else {
            throw CharmError.message("Sign-out is already in progress.")
        }
        if let renewalTask { _ = try? await renewalTask.value }
        try sessionKeychain?.preserveMatterTokenFromSession(installation: matterInstallationID)
        signOutRequested = true
        UserDefaults.standard.set(true, forKey: signOutPendingKey)
        authEpoch += 1 // Invalidate requests started before Sign Out.
        let expectedEpoch = authEpoch
        signingOut = true
        defer {
            if authEpoch == expectedEpoch {
                authEpoch += 1 // Also invalidate requests started during revocation.
                authenticated = false
                signingOut = false
                cookies.removeAll()
                accountEmail = ""
                refreshToken = nil
                refreshExpiresAt = nil
                matterControllerToken = nil
                try? sessionKeychain?.clear()
            }
        }
        var localClearError: Error?
        do { try sessionKeychain?.clear() } catch { localClearError = error }
        // Revoking a mobile session also invalidates its Django access session.
        // Sending a second logout request with that now-dead cookie can produce
        // a spurious failure even though server sign-out already succeeded.
        let hadDeviceToken = refreshToken != nil
        var serverSignedOut = !hadDeviceToken && cookies["sessionid"] == nil
        if let token = refreshToken {
            let body = try JSONSerialization.data(withJSONObject: ["refresh_token": token])
            if let (status, _) = try? await send(
                "POST", "/account/mobile-session/revoke/",
                body: body, type: "application/json"
            ) {
                serverSignedOut = status == 200
            }
        }
        if !serverSignedOut, cookies["sessionid"] != nil {
            if let (status, _) = try? await send(
                "POST", "/account/logout/",
                body: Data(), type: "application/x-www-form-urlencoded"
            ) {
                // Django redirects even when the cookie has already expired.
                // That redirect cannot prove a separate device token was revoked.
                if !hadDeviceToken { serverSignedOut = status == 302 || status == 303 }
            }
        }
        if !serverSignedOut {
            throw CharmError.serverSignOutUnconfirmed
        }
        if localClearError != nil { try sessionKeychain?.clear() }
    }

    func forgetSavedSession() throws {
        signOutRequested = true
        UserDefaults.standard.set(true, forKey: signOutPendingKey)
        try sessionKeychain?.clear()
    }

    func voiceUsage(arabic: Bool) async throws -> [String: Any] {
        let (status, data) = try await send(
            "GET", "\(arabic ? "/ar" : "")/design-preview/charm/voice/usage/"
        )
        guard status == 200, let value = object(data) else {
            throw CharmError.message("Could not load voice allowance.")
        }
        return value
    }

    func voiceHistory(arabic: Bool) async throws -> [String: Any] {
        let (status, data) = try await send(
            "GET", "\(arabic ? "/ar" : "")/design-preview/charm/voice/history/"
        )
        guard status == 200, let value = object(data) else {
            throw CharmError.message("Could not load voice history.")
        }
        return value
    }

    func chatUsage(arabic: Bool) async throws -> [String: Any] {
        let (status, data) = try await send(
            "GET", "\(arabic ? "/ar" : "")/design-preview/charm/usage/"
        )
        guard status == 200, let value = object(data) else {
            throw CharmError.message("Could not load chat usage.")
        }
        return value
    }

    func localVoiceToken(arabic: Bool) async throws -> LocalVoiceCredentials {
        let payload = try JSONSerialization.data(withJSONObject: [
            "language": arabic ? "ar" : "en"
        ])
        let (status, data) = try await send(
            "POST", "\(arabic ? "/ar" : "")/design-preview/charm/voice/local/token/",
            body: payload, type: "application/json"
        )
        let value = object(data)
        guard status == 200,
              let value,
              let address = value["url"] as? String,
              let url = URL(string: address),
              ["ws", "wss"].contains(url.scheme ?? ""),
              url.host != nil,
              url.user == nil, url.password == nil,
              let token = value["token"] as? String, !token.isEmpty,
              let room = value["room"] as? String, !room.isEmpty else {
            throw CharmError.message((value?["error"] as? String) ??
                                     "Local voice is unavailable. Check the LAN server and sign in again.")
        }
        return LocalVoiceCredentials(url: url, token: token, room: room)
    }

    func openVoice(sdp: String, arabic: Bool) async throws -> [String: Any] {
        let payload = try JSONSerialization.data(withJSONObject: ["sdp": sdp, "output_mode": "gpt_live"])
        let (status, data) = try await send(
            "POST", "\(arabic ? "/ar" : "")/design-preview/charm/voice/sessions/",
            body: payload, type: "application/json"
        )
        let value = object(data)
        guard status == 201, let value else {
            throw CharmError.message((value?["error"] as? String) ?? "Voice connection failed.")
        }
        return value
    }

    func waitForVoiceReasoning(path: String) async throws {
        let uuid = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
        guard path.range(of: "^(/ar)?/design-preview/charm/voice/sessions/" + uuid + "/ready/$",
                         options: .regularExpression) != nil else {
            throw CharmError.message("The voice readiness address was invalid.")
        }
        try await withThrowingTaskGroup(of: Void.self) { group in
            group.addTask {
                while !Task.isCancelled {
                    if try await self.voiceReasoningReady(path: path) { return }
                    try await Task.sleep(for: .milliseconds(250))
                }
                throw CancellationError()
            }
            group.addTask {
                try await Task.sleep(for: .seconds(8))
                throw CharmError.message("The voice reasoner did not become ready. Please try again.")
            }
            defer { group.cancelAll() }
            _ = try await group.next()
        }
    }

    private func voiceReasoningReady(path: String) async throws -> Bool {
        let (status, data) = try await send("GET", path)
        guard status == 200, let ready = object(data)?["ready"] as? Bool else {
            throw CharmError.message("Could not check the voice reasoner readiness.")
        }
        return ready
    }

    func voiceReplies(path: String) async throws -> ControlledVoiceEnvelope {
        _ = try ControlledVoicePaths(replies: path)
        let (status, data) = try await send("GET", path)
        guard status == 200, data.count <= 128 * 1024 else {
            throw CharmError.message("Could not check the approved voice reply.")
        }
        return try JSONDecoder().decode(ControlledVoiceEnvelope.self, from: data)
    }

    private func validateVoiceReplyPath(_ path: String, suffix: String) throws {
        let uuid = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
        let pattern = "^(/ar)?/design-preview/charm/voice/sessions/" + uuid + "/replies/" + uuid + suffix + "$"
        guard path.range(of: pattern, options: .regularExpression) != nil else {
            throw CharmError.message("The approved voice reply address was invalid.")
        }
    }

    func voiceReplyAudio(path: String) async throws -> Data {
        try validateVoiceReplyPath(path, suffix: "/audio/\\?segment=(0|[1-9][0-9]?)")
        try Task.checkCancellation()
        try await waitForSessionRenewal(for: path)
        try Task.checkCancellation() // Shared renewal itself must remain alive for other requests.
        let expectedEpoch = authEpoch
        guard !signingOut, !signOutRequested else { throw signInNeeded }
        let cookieRevision = cookieGeneration
        var value = try request("POST", path, body: Data("{}".utf8),
                                type: "application/json", accept: "audio/mpeg")
        value.timeoutInterval = 30
        // A segment claim can start paid synthesis. Never repeat this POST,
        // including after an uncertain connection, CSRF, or authentication error.
        let (bytes, response) = try await session.bytes(for: value, delegate: redirectDelegate)
        guard authEpoch == expectedEpoch, !signingOut, !signOutRequested else { throw signInNeeded }
        guard let http = response as? HTTPURLResponse else {
            throw CharmError.message("The speech server did not respond.")
        }
        if cookieGeneration == cookieRevision { remember(http, for: value.url!) }
        let maximum = 2 * 1024 * 1024
        guard http.statusCode == 200,
              http.mimeType?.lowercased() == "audio/mpeg",
              response.expectedContentLength <= Int64(maximum) else {
            throw CharmError.message("The approved reply could not be rendered. Please speak again.")
        }
        var audio = Data()
        for try await byte in bytes {
            try Task.checkCancellation()
            guard authEpoch == expectedEpoch, !signingOut, !signOutRequested else { throw signInNeeded }
            guard audio.count < maximum else { throw CharmError.message("The voice reply exceeded its size limit.") }
            audio.append(byte)
        }
        guard !audio.isEmpty else { throw CharmError.message("The approved voice reply was empty.") }
        return audio
    }

    func acknowledgeVoiceReply(path: String, revision: Int) async throws {
        try validateVoiceReplyPath(path, suffix: "/ack/")
        guard revision >= 0 else { throw CharmError.message("The voice reply revision was invalid.") }
        let payload = try JSONSerialization.data(withJSONObject: ["turn_revision": revision, "status": "played"])
        let (status, _) = try await send("POST", path, body: payload, type: "application/json")
        guard status == 200 else { throw CharmError.message("Voice playback confirmation was not accepted.") }
    }

    func closeVoice(path: String) async {
        let pattern = "^(/ar)?/design-preview/charm/voice/sessions/[0-9a-fA-F-]{36}/close/$"
        guard path.range(of: pattern, options: .regularExpression) != nil else { return }
        _ = try? await send("POST", path, body: Data("{}".utf8), type: "application/json")
    }

    private var matterInstallationID: String {
        let key = "charm.matter.installation-id"
        if let value = UserDefaults.standard.string(forKey: key), UUID(uuidString: value) != nil {
            return value
        }
        let value = UUID().uuidString
        UserDefaults.standard.set(value, forKey: key)
        return value
    }

    func homeAssistant(_ endpoint: String, payload: [String: Any] = [:]) async throws -> [String: Any] {
        var payload = payload
        if endpoint == "setup/" { payload["installation_id"] = matterInstallationID }
        let body = try JSONSerialization.data(withJSONObject: payload)
        // Foundation prints UUIDs with uppercase hex; use Django's canonical
        // lowercase spelling for every connection and command path component.
        let canonicalEndpoint = endpoint.split(separator: "/", omittingEmptySubsequences: false)
            .map { UUID(uuidString: String($0))?.uuidString.lowercased() ?? String($0) }
            .joined(separator: "/")
        let path = "/design-preview/charm/home-assistant/" + canonicalEndpoint
        let expectedEpoch = authEpoch
        let controllerGeneration = controllerRegistrationGeneration
        var (status, data) = try await send("POST", path, body: body, type: "application/json")
        if endpoint == "setup/", status == 403,
           object(data)?["error"] as? String == "Mobile controller authentication required." {
            // Setup rejects before mutation. Repair its mobile-session binding
            // once; bridge commands, receipts and settings are never replayed.
            try await repairMobileControllerRegistration(rejectedGeneration: controllerGeneration)
            (status, data) = try await send("POST", path, body: body, type: "application/json",
                                          expectedAuthEpoch: expectedEpoch)
            if status == 403,
               object(data)?["error"] as? String == "Mobile controller authentication required." {
                throw controllerSignInNeeded
            }
        }
        guard status == 200, let response = object(data) else {
            let fallback = status == 404
                ? "Home Assistant connection endpoint was not found. Update Charm or reconnect."
                : "Could not contact the Home Assistant bridge."
            throw CharmError.message(object(data)?["error"] as? String ?? fallback)
        }
        return response
    }

    func syncMatterLights(_ lights: [MatterLight]) async throws -> [MatterAgentCommand] {
        let reportedNow = Date()
        let payload = try JSONSerialization.data(withJSONObject: [
            "installation_id": matterInstallationID,
            "lights": lights.map { light in
                ["node_id": String(light.id), "name": light.name,
                 "endpoint": Int(light.endpoint),
                 "is_on": light.reportedAt != nil ? (light.isOn as Any? ?? NSNull()) : NSNull(),
                 "brightness": light.brightnessReportedAt != nil
                     ? (light.brightness as Any? ?? NSNull()) : NSNull(),
                 "kind": light.kind ?? "light",
                 "product_name": light.productName ?? "",
                 "device_type": light.deviceType.map { Int($0) } as Any? ?? NSNull(),
                 "supports_on_off": light.supportsOnOff ?? true,
                 "supports_level": light.supportsLevel ?? (light.brightness != nil),
                 "observation_source": "matter",
                 "attributes": (light.observedAttributes ?? []).filter { attribute in
                     reportedNow.timeIntervalSince(attribute.reportedAt) <= 60
                 }.map { attribute in
                     ["cluster_id": Int(attribute.clusterID),
                      "attribute_id": Int(attribute.attributeID),
                      "value": attribute.value,
                      "report_age_seconds": max(0,
                          reportedNow.timeIntervalSince(attribute.reportedAt))] as [String: Any]
                 },
                 "report_age_seconds": light.reportedAt.map {
                     max(0, reportedNow.timeIntervalSince($0))
                 } as Any? ?? NSNull(),
                 "brightness_report_age_seconds": light.brightnessReportedAt.map {
                     max(0, reportedNow.timeIntervalSince($0))
                 } as Any? ?? NSNull()] as [String: Any]
            },
        ])
        let (status, data) = try await send(
            "POST", "/design-preview/charm/devices/sync/", body: payload,
            type: "application/json"
        )
        guard status == 200, let values = object(data)?["commands"] as? [[String: Any]] else {
            throw CharmError.message("Could not sync Matter lights with Charm.")
        }
        return values.compactMap { value in
            guard let idText = value["id"] as? String, let id = UUID(uuidString: idText),
                  let nodeText = value["node_id"] as? String,
                  let nodeID = UInt64(nodeText),
                  let endpointNumber = value["endpoint"] as? Int,
                  let endpoint = UInt16(exactly: endpointNumber),
                  let action = value["action"] as? String,
                  ["power", "brightness"].contains(action),
                  let number = value["value"] as? Int else { return nil }
            return MatterAgentCommand(id: id, nodeID: nodeID, endpoint: endpoint,
                                      action: action, value: number)
        }
    }

    func reportMatterCommand(_ command: MatterAgentCommand,
                             succeeded: Bool, confirmed: Bool = false,
                             startedAt: Date? = nil, error: String = "",
                             light: MatterLight? = nil) async throws -> String {
        let receiptNow = Date()
        var payload: [String: Any] = [
            "installation_id": matterInstallationID, "succeeded": succeeded,
            "confirmed": confirmed,
            "error": String(error.prefix(160)),
        ]
        if succeeded {
            guard let startedAt else {
                throw CharmError.message("Matter command has no start time.")
            }
            payload["command_age_seconds"] = max(0, receiptNow.timeIntervalSince(startedAt))
        }
        if confirmed {
            guard succeeded, let light, let startedAt else {
                throw CharmError.message("Matter confirmation has no device observation.")
            }
            if command.action == "power" {
                guard let power = light.isOn, let reportedAt = light.reportedAt,
                      reportedAt > startedAt else {
                    throw CharmError.message("Matter power has no device observation.")
                }
                payload["is_on"] = power
                payload["report_age_seconds"] = max(0, receiptNow.timeIntervalSince(reportedAt))
            } else {
                guard let brightness = light.brightness,
                      let reportedAt = light.brightnessReportedAt,
                      reportedAt > startedAt else {
                    throw CharmError.message("Matter brightness has no device observation.")
                }
                payload["brightness"] = brightness
                payload["report_age_seconds"] = max(0, receiptNow.timeIntervalSince(reportedAt))
            }
        }
        let body = try JSONSerialization.data(withJSONObject: payload)
        let (status, data) = try await send(
            "POST", "/design-preview/charm/devices/commands/\(command.id.uuidString)/result/",
            body: body, type: "application/json"
        )
        guard status == 200,
              let receipt = object(data)?["status"] as? String,
              ["accepted", "succeeded", "failed", "expired"].contains(receipt) else {
            throw CharmError.message("Matter command result was not accepted.")
        }
        return receipt
    }

    static func debugRoute(_ path: String) -> String {
        if path.contains("/home-assistant/") { return "home_assistant" }
        if path.contains("/voice/") { return "voice" }
        if path.contains("/devices/") { return "matter" }
        if path.contains("/automations/") { return "automation" }
        if path.contains("/conversations/") { return "chat" }
        if path.hasPrefix("/account/") { return "account" }
        return "other"
    }

    func stopDiagnostics() {
        debugGeneration += 1
        debugEnabled = false
        debugExpiresAt = nil
        debugEvents.removeAll()
        debugUploadTask?.cancel()
        debugUploadTask = nil
        debugUploadFailures = 0
    }

    func diagnosticsStatus() async throws -> [String: Any] {
        let epoch = authEpoch
        let generation = debugGeneration
        let (status, data) = try await send("GET", "/design-preview/charm/debug/status/")
        guard epoch == authEpoch, generation == debugGeneration else { throw CancellationError() }
        guard status == 200, let value = object(data) else {
            throw CharmError.message("Could not load debug mode.")
        }
        debugEnabled = value["enabled"] as? Bool == true
        debugExpiresAt = date(value["expires_at"])
        if !debugEnabled { stopDiagnostics() }
        return value
    }

    func setDiagnostics(enabled: Bool) async throws -> [String: Any] {
        // Fence older status replies and uploads before changing capture. A
        // delayed bootstrap GET must not undo this explicit user choice.
        stopDiagnostics()
        let epoch = authEpoch
        let generation = debugGeneration
        let body = try JSONSerialization.data(withJSONObject: ["enabled": enabled])
        let (status, data) = try await send("POST", "/design-preview/charm/debug/settings/",
            body: body, type: "application/json")
        guard epoch == authEpoch, generation == debugGeneration else { throw CancellationError() }
        guard status == 200, let value = object(data) else {
            throw CharmError.message("Could not change debug mode.")
        }
        if !enabled { stopDiagnostics() }
        else {
            debugEnabled = value["enabled"] as? Bool == true
            debugExpiresAt = date(value["expires_at"])
            recordDiagnostic("app", "enabled")
        }
        return value
    }

    func recentDiagnostics() async throws -> [String: Any] {
        let epoch = authEpoch
        let (status, data) = try await send("GET", "/design-preview/charm/debug/events/?limit=100")
        guard epoch == authEpoch, status == 200, let value = object(data) else {
            throw CharmError.message("Could not load debug events.")
        }
        return value
    }

    func diagnosticOwnerScope() -> Int { authEpoch }

    func recordDiagnostic(_ component: String, _ stage: String, code: String = "",
                          durationMS: Int? = nil, details: [String: CharmDebugValue] = [:],
                          ownerScope: Int? = nil) {
        if let ownerScope, ownerScope != authEpoch { return }
        guard authenticated, !signingOut, !signOutRequested, debugEnabled,
              let debugExpiresAt, debugExpiresAt > Date() else { return }
        // Typed callers supply codes and enums, never response bodies, URLs,
        // headers, transcripts, audio or arbitrary exception descriptions.
        debugEvents.append(CharmDebugEvent(component: component, stage: stage, code: code,
            duration_ms: durationMS.map { max(0, min($0, 600000)) }, details: details))
        if debugEvents.count > 200 { debugEvents.removeFirst(debugEvents.count - 200) }
        scheduleDiagnosticsUpload()
    }

    private func scheduleDiagnosticsUpload() {
        guard debugEnabled, debugUploadTask == nil, !debugEvents.isEmpty else { return }
        let generation = debugGeneration
        let delay = min(60, 3 * (1 << min(debugUploadFailures, 5)))
        debugUploadTask = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(delay)) }
            catch { return }
            await self?.flushDiagnostics(generation: generation)
        }
    }

    private func flushDiagnostics(generation: Int) async {
        guard generation == debugGeneration else { return }
        defer {
            if generation == debugGeneration {
                debugUploadTask = nil
                scheduleDiagnosticsUpload()
            }
        }
        guard debugEnabled,
              let debugExpiresAt, debugExpiresAt > Date(), authenticated,
              !signingOut, !signOutRequested else { stopDiagnostics(); return }
        let batch = Array(debugEvents.prefix(50))
        do {
            let encoded = try JSONEncoder().encode(batch)
            let events = try JSONSerialization.jsonObject(with: encoded)
            let body = try JSONSerialization.data(withJSONObject: [
                "installation_id": matterInstallationID, "events": events])
            let epoch = authEpoch
            let controllerGeneration = controllerRegistrationGeneration
            var (status, data) = try await send("POST", "/design-preview/charm/debug/events/",
                body: body, type: "application/json")
            if status == 403, object(data)?["error"] as? String == "Mobile controller authentication required." {
                try await repairMobileControllerRegistration(rejectedGeneration: controllerGeneration)
                guard epoch == authEpoch, generation == debugGeneration else { return }
                (status, data) = try await send("POST", "/design-preview/charm/debug/events/",
                    body: body, type: "application/json", expectedAuthEpoch: epoch)
            }
            guard generation == debugGeneration else { return }
            if status == 200, let value = object(data) {
                if value["enabled"] as? Bool == false { stopDiagnostics(); return }
                if value["accepted"] as? Int == batch.count {
                    let ids = Set(batch.map(\.localID))
                    debugEvents.removeAll { ids.contains($0.localID) }
                    debugUploadFailures = 0
                    return
                }
            }
            if (400..<500).contains(status), status != 408, status != 429 {
                // Schema/auth/endpoint failures need a deliberate refresh or
                // user toggle; background retries cannot repair them.
                stopDiagnostics()
                return
            }
        } catch {
            // Keep at most 200 events in RAM through an outage. Debug upload
            // cannot fail a home operation or recursively log its own failure.
        }
        guard generation == debugGeneration else { return }
        debugUploadFailures += 1
        if debugUploadFailures >= 8 { stopDiagnostics() }
    }

    func pendingAutomationEvents(cursor: String? = nil) async throws -> ([CharmAutomationEvent], String?) {
        var query = URLComponents()
        query.queryItems = [URLQueryItem(name: "limit", value: "3")]
        if let cursor {
            guard cursor.count <= 200 else {
                throw CharmError.message("Invalid automation alert cursor.")
            }
            query.queryItems?.append(URLQueryItem(name: "cursor", value: cursor))
        }
        guard let encoded = query.percentEncodedQuery else {
            throw CharmError.message("Could not load automation alerts.")
        }
        let path = "/design-preview/charm/automations/events/?\(encoded)"
        let (status, data) = try await send("GET", path)
        guard status == 200, let value = object(data),
              let rows = value["events"] as? [[String: Any]] else {
            throw CharmError.message("Could not load automation alerts.")
        }
        let events = rows.compactMap { row -> CharmAutomationEvent? in
            guard let idText = row["id"] as? String,
                  let id = UUID(uuidString: idText),
                  let title = row["title"] as? String else { return nil }
            return CharmAutomationEvent(
                id: id, title: title,
                notificationScheduled: row["notification_scheduled_at"] is String,
                outcome: row["outcome"] as? String ?? "unknown"
            )
        }
        let nextCursor = value["next_cursor"] as? String
        if let nextCursor, nextCursor.count > 200 || nextCursor == cursor {
            throw CharmError.message("Automation alert pagination failed.")
        }
        return (events, nextCursor)
    }

    func reportAutomationEventReceipt(_ ids: [UUID], stage: String) async throws {
        guard !ids.isEmpty else { return }
        guard ["notification_scheduled", "acknowledged"].contains(stage) else {
            throw CharmError.message("Invalid automation alert stage.")
        }
        for start in stride(from: 0, to: ids.count, by: 30) {
            let batch = ids[start..<min(start + 30, ids.count)]
            let body = try JSONSerialization.data(withJSONObject: [
                "ids": batch.map(\.uuidString), "stage": stage,
            ])
            let (status, _) = try await send(
                "POST", "/design-preview/charm/automations/events/receipt/",
                body: body, type: "application/json"
            )
            guard status == 200 else {
                throw CharmError.message("Could not report automation alert delivery.")
            }
        }
    }

    func acknowledgeAutomationEvents(_ ids: [UUID]) async throws {
        guard !ids.isEmpty else { return }
        let body = try JSONSerialization.data(withJSONObject: [
            "ids": ids.map(\.uuidString),
        ])
        let (status, _) = try await send(
            "POST", "/design-preview/charm/automations/events/acknowledge/",
            body: body, type: "application/json"
        )
        guard status == 200 else { throw CharmError.message("Could not acknowledge automation alerts.") }
    }

    private func checkedChatPath(_ path: String) throws -> String {
        let pattern = "^(/ar)?/design-preview/charm/conversations/([0-9a-fA-F-]{36}/(messages/|reply/)?|)$"
        guard path.range(of: pattern, options: .regularExpression) != nil else {
            throw CharmError.message("Invalid conversation address.")
        }
        return path
    }

    func conversations(arabic: Bool, archived: Bool = false) async throws -> [[String: Any]] {
        let path = "\(arabic ? "/ar" : "")/design-preview/charm/conversations/\(archived ? "?archived=1" : "")"
        let (status, data) = try await send("GET", path)
        guard status == 200,
              let items = object(data)?["conversations"] as? [[String: Any]] else {
            throw CharmError.message("Could not load conversations.")
        }
        return items
    }

    func conversation(path: String) async throws -> [String: Any] {
        let (status, data) = try await send("GET", checkedChatPath(path))
        guard status == 200, let detail = object(data) else {
            throw CharmError.message("Could not open this conversation.")
        }
        return detail
    }

    func deleteConversation(path: String) async throws {
        let (status, data) = try await send("DELETE", checkedChatPath(path))
        guard status == 200, object(data)?["deleted"] as? Bool == true else {
            throw CharmError.message(
                (object(data)?["error"] as? String) ?? "Could not delete this conversation."
            )
        }
    }

    func archiveConversation(path: String, archived: Bool) async throws {
        let body = try JSONSerialization.data(withJSONObject: ["archived": archived])
        let (status, data) = try await send(
            "PATCH", checkedChatPath(path), body: body, type: "application/json"
        )
        guard status == 200, object(data)?["archived_at"] != nil else {
            throw CharmError.message("Could not update this conversation.")
        }
    }

    func saveMessage(_ text: String, path: String?, arabic: Bool) async throws -> [String: Any] {
        let destination = try checkedChatPath(
            path ?? "\(arabic ? "/ar" : "")/design-preview/charm/conversations/"
        )
        let (status, data) = try await send(
            "POST", destination,
            body: form(["message": text]),
            type: "application/x-www-form-urlencoded"
        )
        guard status == 201, let value = object(data) else {
            throw CharmError.message(
                (object(data)?["error"] as? String) ?? "Message could not be sent."
            )
        }
        return value
    }

    func streamReply(
        path: String,
        onEvent: @escaping @MainActor (String, [String: Any]) -> Void
    ) async throws {
        try await waitForSessionRenewal(for: path)
        if authenticated, let refreshToken, !refreshToken.isEmpty,
           cookies["sessionid"]?.expiresDate.map({ $0 <= Date().addingTimeInterval(120) }) ?? true {
            guard try await renewSession(email: accountEmail) else { throw signInNeeded }
        }
        let destination = try checkedChatPath(path)
        let recoveryAllowed = canRecoverCSRF("POST", destination)
        let expectedEpoch = authEpoch
        var retriedAfterCSRF = false
        var retriedAfterAuth = false
        while true {
            var value = try request(
                "POST", destination,
                body: Data("thinking=0".utf8),
                type: "application/x-www-form-urlencoded",
                accept: "text/event-stream"
            )
            let expectedCookieGeneration = cookieGeneration
            value.timeoutInterval = 240
            let (bytes, response) = try await session.bytes(for: value, delegate: redirectDelegate)
            guard let http = response as? HTTPURLResponse else {
                throw CharmError.message("The reply did not start.")
            }
            guard authEpoch == expectedEpoch else { throw signInNeeded }
            if cookieGeneration == expectedCookieGeneration {
                remember(http, for: value.url!)
            }
            if !retriedAfterAuth, try await waitForRenewalAfterRejection(
                http, path: destination, expectedEpoch: expectedEpoch,
                expectedCookieGeneration: expectedCookieGeneration
            ) {
                retriedAfterAuth = true
                continue
            }
            if isCSRFRejection(http), recoveryAllowed, !retriedAfterCSRF {
                try await refreshCSRF(authEpoch: expectedEpoch)
                retriedAfterCSRF = true
                continue
            }
            if isCSRFRejection(http), recoveryAllowed { throw signInNeeded }
            if !retriedAfterAuth,
               canRenewAfterAccessRejection(http.statusCode, destination) {
                if cookieGeneration == expectedCookieGeneration {
                    guard try await renewSession(email: accountEmail) else { throw signInNeeded }
                }
                retriedAfterAuth = true
                continue
            }
            if !retriedAfterAuth, http.statusCode == 404, authenticated,
               refreshToken != nil {
                if cookieGeneration != expectedCookieGeneration {
                    retriedAfterAuth = true
                    continue
                }
                // A missing conversation and a hidden signed-out workspace
                // both return 404. Probe a fixed endpoint before retrying the
                // reply so a deleted chat never rotates a valid device token.
                let beforeProbe = cookieGeneration
                let (probeStatus, _) = try await send(
                    "GET", "/design-preview/charm/voice/usage/"
                )
                if probeStatus == 200, cookieGeneration != beforeProbe {
                    retriedAfterAuth = true
                    continue
                }
            }
            if http.statusCode == 403,
               (http.value(forHTTPHeaderField: "Content-Type") ?? "")
                   .lowercased().contains("json") {
                var body = Data()
                for try await byte in bytes {
                    guard body.count < 64_000 else { break }
                    body.append(byte)
                }
                throw CharmError.message(
                    (object(body)?["error"] as? String) ?? "The reply was not allowed."
                )
            }
            guard http.statusCode == 200 || http.statusCode == 202 else {
                throw CharmError.message("The reply could not start. Sign in again if needed.")
            }
            let contentType = http.value(forHTTPHeaderField: "Content-Type") ?? ""
            if contentType.contains("application/json") {
                var body = Data()
                for try await byte in bytes {
                    guard body.count < 1_000_000 else {
                        throw CharmError.message("The reply was too large.")
                    }
                    body.append(byte)
                }
                guard let detail = object(body) else {
                    throw CharmError.message("The reply was invalid.")
                }
                await MainActor.run { onEvent("complete", ["detail": detail]) }
                return
            }
            guard contentType.contains("text/event-stream") else {
                throw CharmError.message("The reply stream was unavailable.")
            }
            var parser = SSEFrameParser()
            for try await byte in bytes {
                if let frame = try parser.accept(byte),
                   let json = object(frame.payload) {
                    await MainActor.run { onEvent(frame.name, json) }
                }
            }
            if let frame = try parser.finish(),
               let json = object(frame.payload) {
                await MainActor.run { onEvent(frame.name, json) }
            }
            return
        }
    }
}


/// URLSession.AsyncBytes.lines discards empty lines. SSE uses those blank lines to
/// delimit events, so parse the raw newline bytes instead.
private struct SSEFrameParser {
    private var line = Data()
    private var event = "message"
    private var data: [String] = []
    private var payloadSize = 0
    private let limit = 1_000_000

    mutating func accept(_ byte: UInt8) throws -> (name: String, payload: Data)? {
        if byte != 10 {
            guard line.count < limit else { throw CharmError.message("The reply was too large.") }
            line.append(byte)
            return nil
        }
        let text = String(decoding: line, as: UTF8.self).trimmingCharacters(in: .newlines)
        line.removeAll(keepingCapacity: true)
        if text.isEmpty { return emit() }
        if text.hasPrefix("event:") {
            event = String(text.dropFirst(6)).trimmingCharacters(in: .whitespaces)
        } else if text.hasPrefix("data:") {
            var value = String(text.dropFirst(5))
            if value.first == " " { value.removeFirst() }
            payloadSize += value.utf8.count
            guard payloadSize <= limit else { throw CharmError.message("The reply was too large.") }
            data.append(value)
        }
        return nil
    }

    mutating func finish() throws -> (name: String, payload: Data)? {
        if !line.isEmpty {
            // A final event need not have a terminating newline.
            _ = try accept(10)
        }
        return emit()
    }

    private mutating func emit() -> (name: String, payload: Data)? {
        defer {
            event = "message"
            data.removeAll(keepingCapacity: true)
            payloadSize = 0
        }
        guard !data.isEmpty else { return nil }
        return (event, Data(data.joined(separator: "\n").utf8))
    }
}
