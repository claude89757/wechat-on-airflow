import AuthenticationServices
import SwiftUI

struct AppleSignInCard: View {
    @ObservedObject var store: AppStore
    @Environment(\.colorScheme) private var colorScheme
    @State private var currentRawNonce = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("使用 Apple 账号一键登录")
                .font(.headline)
            Text("仅使用 Apple 匿名标识符建立你的专属盯场空间，不索要邮箱或手机号。")
                .font(.caption)
                .foregroundStyle(.secondary)

            SignInWithAppleButton(.signIn) { request in
                let rawNonce = AppleSignInNonce.generate()
                currentRawNonce = rawNonce
                // Zero PII requested (Guideline 4.8 compliant).
                request.requestedScopes = []
                request.nonce = AppleSignInNonce.sha256Hex(rawNonce)
            } onCompletion: { result in
                switch result {
                case .success(let authorization):
                    do {
                        let payload = try AppleCredentialParser.parse(
                            authorization: authorization,
                            rawNonce: currentRawNonce
                        )
                        Task {
                            await store.completeAppleSignIn(payload: payload)
                        }
                    } catch {
                        store.errorMessage = error.localizedDescription
                    }
                case .failure(let error):
                    let nsError = error as NSError
                    // Ignore user-cancelled sheet quietly.
                    if nsError.code != ASAuthorizationError.canceled.rawValue {
                        store.errorMessage = "Apple 登录未完成，请重试。"
                    }
                }
            }
            .signInWithAppleButtonStyle(colorScheme == .dark ? .white : .black)
            .frame(height: 48)
            .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
            .disabled(store.isSigningIn)
        }
        .padding(.vertical, 4)
    }
}
