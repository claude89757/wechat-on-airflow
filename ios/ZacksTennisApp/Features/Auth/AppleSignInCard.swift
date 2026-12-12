import AuthenticationServices
import SwiftUI

struct AppleSignInCard: View {
    @ObservedObject var store: AppStore
    var title: String = "开启你的专属盯场雷达"
    var subtitle: String = "仅使用 Apple 匿名标识同步规则与推送，不索要邮箱或手机号。"
    var palette: ThemePalette?
    var compact: Bool = false
    var forceLightButton: Bool = false

    @Environment(\.colorScheme) private var colorScheme
    @State private var currentRawNonce = ""

    var body: some View {
        let isDark = palette?.isDark ?? (colorScheme == .dark)
        let useWhiteButton = isDark || forceLightButton

        VStack(alignment: .leading, spacing: compact ? 8 : 12) {
            if !compact {
                VStack(alignment: .leading, spacing: 4) {
                    Text(title)
                        .font(.headline.weight(.bold))
                        .foregroundStyle(palette?.textPrimary ?? .primary)
                    Text(subtitle)
                        .font(.caption)
                        .foregroundStyle(palette?.textSecondary ?? .secondary)
                }
            }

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
                    if nsError.code != ASAuthorizationError.canceled.rawValue {
                        store.errorMessage = "Apple 登录未完成，请重试。"
                    }
                }
            }
            .signInWithAppleButtonStyle(useWhiteButton ? .white : .black)
            .frame(height: 50)
            .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
            .disabled(store.isSigningIn)
            .overlay {
                if store.isSigningIn {
                    ProgressView()
                        .tint(useWhiteButton ? .black : .white)
                }
            }
        }
    }
}
