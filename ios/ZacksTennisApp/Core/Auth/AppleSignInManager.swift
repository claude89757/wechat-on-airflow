import AuthenticationServices
import CryptoKit
import Foundation
import Security

struct AppleSignInPayload: Sendable, Equatable {
    let identityToken: String
    let authorizationCode: String?
    let rawNonce: String
}

enum AppleSignInNonce {
    private static let charset = Array("0123456789ABCDEFGHIJKLMNOPQRSTUVXYZabcdefghijklmnopqrstuvwxyz-._")

    static func generate(length: Int = 32) -> String {
        precondition(length > 0)
        var bytes = [UInt8](repeating: 0, count: length)
        let status = SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes)
        if status != errSecSuccess {
            return UUID().uuidString.replacingOccurrences(of: "-", with: "")
        }
        return String(bytes.map { charset[Int($0) % charset.count] })
    }

    static func sha256Hex(_ input: String) -> String {
        let digest = SHA256.hash(data: Data(input.utf8))
        return digest.map { String(format: "%02x", $0) }.joined()
    }
}

enum AppleCredentialParser {
    static func parse(
        authorization: ASAuthorization,
        rawNonce: String
    ) throws -> AppleSignInPayload {
        guard let credential = authorization.credential as? ASAuthorizationAppleIDCredential,
              let tokenData = credential.identityToken,
              let identityToken = String(data: tokenData, encoding: .utf8),
              !identityToken.isEmpty else {
            throw APIError.serverError(statusCode: 400, message: "未能获取 Apple 登录凭证，请重试。")
        }
        let authCode: String?
        if let codeData = credential.authorizationCode,
           let parsed = String(data: codeData, encoding: .utf8),
           !parsed.isEmpty {
            authCode = parsed
        } else {
            authCode = nil
        }
        return AppleSignInPayload(
            identityToken: identityToken,
            authorizationCode: authCode,
            rawNonce: rawNonce
        )
    }
}
