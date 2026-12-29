import Foundation
import Security
import CryptoKit
import UIKit

enum ArchiveError: LocalizedError {
    case message(String)
    case status(Int)
    var errorDescription: String? {
        switch self {
        case .status(400): return "Проверьте фильтры, примеры лиц и готовность данных поиска."
        case .message(let text): return text
        case .status(401): return "Проверьте имя и пароль или войдите заново."
        case .status(403): return "Проверьте адрес и подключение к домашней сети."
        case .status(404): return "Файл или раздел недоступен."
        case .status(409): return "Передача прервалась. Продолжите загрузку."
        case .status(413): return "Слишком большой фрагмент."
        case .status(422): return "Сервер не смог проверить оригинал."
        case .status(429): return "Слишком много попыток. Попробуйте позже."
        case .status(507): return "На сервере заканчивается свободное место."
        case .status(let code): return "Ошибка сервера (\(code))."
        }
    }
}

struct Endpoint: Equatable {
    let origin: URL
    let pin: String
    init(_ address: String, pin: String) throws {
        let input = address.trimmingCharacters(in: .whitespacesAndNewlines)
        let raw = input.contains("://") ? input : "https://" + input
        guard var parts = URLComponents(string: raw), parts.scheme?.lowercased() == "https",
              let host = parts.host, !host.isEmpty, parts.user == nil, parts.password == nil,
              parts.query == nil, parts.fragment == nil, parts.path.isEmpty || parts.path == "/",
              (1...65535).contains(parts.port ?? 443) else {
            throw ArchiveError.message("Нужен адрес HTTPS с портом, без пути и пароля.")
        }
        parts.scheme = "https"
        parts.host = host.lowercased()
        parts.path = ""
        guard let url = parts.url else { throw ArchiveError.message("Проверьте адрес сервера.") }
        let fingerprint = pin.uppercased().filter { !$0.isWhitespace && $0 != ":" }
        guard fingerprint.isEmpty || (fingerprint.count == 64 && fingerprint.allSatisfy(\.isHexDigit)) else {
            throw ArchiveError.message("Проверьте отпечаток SHA-256 сертификата.")
        }
        self.origin = url
        self.pin = fingerprint
    }
    func url(_ path: String) throws -> URL {
        guard path.hasPrefix("/"), !path.hasPrefix("//"),
              let url = URL(string: path, relativeTo: origin)?.absoluteURL,
              url.host == origin.host, url.scheme == "https", url.port == origin.port else {
            throw URLError(.badURL)
        }
        return url
    }
}

final class Trust: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    let endpoint: Endpoint
    init(_ value: Endpoint) { endpoint = value }
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        let space = challenge.protectionSpace
        guard space.authenticationMethod == NSURLAuthenticationMethodServerTrust,
              space.host.lowercased() == endpoint.origin.host?.lowercased(),
              space.port == (endpoint.origin.port ?? 443), let trust = space.serverTrust else {
            completionHandler(.cancelAuthenticationChallenge, nil); return
        }
        if endpoint.pin.isEmpty {
            completionHandler(.performDefaultHandling, nil); return
        }
        guard let chain = SecTrustCopyCertificateChain(trust) as? [SecCertificate], let leaf = chain.first,
              SHA256.hash(data: SecCertificateCopyData(leaf) as Data).hex.uppercased() == endpoint.pin,
              SecTrustSetPolicies(trust, SecPolicyCreateSSL(true, space.host as CFString)) == errSecSuccess,
              SecTrustSetAnchorCertificates(trust, [leaf] as CFArray) == errSecSuccess,
              SecTrustSetAnchorCertificatesOnly(trust, true) == errSecSuccess,
              SecTrustEvaluateWithError(trust, nil) else {
            completionHandler(.cancelAuthenticationChallenge, nil); return
        }
        completionHandler(.useCredential, URLCredential(trust: trust))
    }
}

extension Digest {
    var hex: String { map { String(format: "%02x", $0) }.joined() }
}

/// Each login owns a private session, in-memory cookies and a bounded thumbnail cache.
final class ArchiveAPI: @unchecked Sendable {
    let endpoint: Endpoint
    private let session: URLSession
    private let images = NSCache<NSString, UIImage>()
    var expired: (@MainActor @Sendable () -> Void)?
    init(_ endpoint: Endpoint, protocolClasses: [AnyClass]? = nil) {
        self.endpoint = endpoint
        let config = URLSessionConfiguration.ephemeral
        config.urlCache = nil
        config.urlCredentialStorage = nil
        config.httpCookieAcceptPolicy = .always
        config.httpShouldSetCookies = true
        config.httpMaximumConnectionsPerHost = 6
        config.timeoutIntervalForRequest = 90
        config.timeoutIntervalForResource = 3600
        if let protocolClasses { config.protocolClasses = protocolClasses }
        session = URLSession(configuration: config, delegate: Trust(endpoint), delegateQueue: nil)
        images.totalCostLimit = 72 * 1024 * 1024
        images.countLimit = 1200
    }
    deinit { close() }
    func close() { session.invalidateAndCancel(); images.removeAllObjects() }
    func request(_ path: String, method: String = "GET", cellular: Bool = true) throws -> URLRequest {
        var r = URLRequest(url: try endpoint.url(path))
        r.mainDocumentURL = endpoint.origin
        r.httpMethod = method
        r.allowsCellularAccess = cellular
        if method != "GET" {
            r.setValue(endpoint.origin.absoluteString, forHTTPHeaderField: "Origin")
            r.setValue("1", forHTTPHeaderField: "X-FotoArchive")
            r.setValue(method == "PUT" ? "application/octet-stream" : "application/json",
                       forHTTPHeaderField: "Content-Type")
        }
        return r
    }
    private func validate(_ response: URLResponse) throws {
        guard let http = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
        if http.statusCode == 401, response.url?.path != "/api/login" {
            Task { @MainActor in self.expired?() }
        }
        guard (200...299).contains(http.statusCode) else { throw ArchiveError.status(http.statusCode) }
    }
    func data(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let (data, reply) = try await session.data(for: request)
        try validate(reply)
        guard let http = reply as? HTTPURLResponse else { throw URLError(.badServerResponse) }
        return (data, http)
    }
    func get<T: Decodable>(_ path: String) async throws -> T {
        let (bytes, _) = try await data(request(path))
        return try JSONDecoder().decode(T.self, from: bytes)
    }
    func post<T: Decodable, Body: Encodable>(_ name: String, _ body: Body, cellular: Bool = true) async throws -> T {
        var r = try request("/api/" + name, method: "POST", cellular: cellular)
        if name == "phone/check" || name == "phone/begin" || name == "phone/finish" {
            r.timeoutInterval = 1800
        }
        r.httpBody = try JSONEncoder().encode(body)
        let (bytes, _) = try await data(r)
        return try JSONDecoder().decode(T.self, from: bytes)
    }
    func send(_ bytes: Data, path: String, cellular: Bool) async throws -> Data {
        let r = try request(path, method: "PUT", cellular: cellular)
        let (data, reply) = try await session.upload(for: r, from: bytes)
        try validate(reply)
        return data
    }
    func image(_ path: String) async throws -> UIImage {
        if let cached = images.object(forKey: path as NSString) { return cached }
        let (bytes, _) = try await data(request(path))
        try Task.checkCancellation()
        guard let raw = UIImage(data: bytes) else { throw ArchiveError.message("Не удалось прочитать изображение.") }
        let image = await raw.byPreparingForDisplay() ?? raw
        images.setObject(image, forKey: path as NSString, cost: (image.cgImage?.bytesPerRow ?? 0) * (image.cgImage?.height ?? 0))
        return image
    }
    func download(_ path: String, to file: URL) async throws {
        let (temp, reply) = try await session.download(for: request(path))
        try validate(reply)
        try Task.checkCancellation()
        try FileManager.default.moveItem(at: temp, to: file)
    }
}
