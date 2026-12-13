import Foundation
import UIKit
@preconcurrency import UserNotifications

enum CourtNotificationAction {
    static let categoryID = "COURT_ALERT"
    static let pauseDateActionID = "PAUSE_DATE"
    static let openVenueNotificationName = Notification.Name("zacks.ios.openVenueFromPush")
    static let apnsTokenUpdatedNotificationName = Notification.Name("zacks.ios.apnsTokenUpdated")
    static let datePausesUpdatedNotificationName = Notification.Name("zacks.ios.datePausesUpdated")
}

struct PendingVenuePushNavigation: Equatable, Sendable {
    let venueId: String
    let bookingDate: String?
}

/// Buffers cold-launch APNs token registrations and notification taps until AppStore attaches.
@MainActor
final class PushEventBridge {
    static let shared = PushEventBridge()

    private(set) var latestApnsToken: String?
    private(set) var latestApnsEnvironment: String = ZacksAppDelegate.currentApnsEnvironment
    private var pendingVenueNavigation: PendingVenuePushNavigation?

    private init() {}

    func recordApnsToken(_ token: String, environment: String) {
        latestApnsToken = token
        latestApnsEnvironment = environment
        NotificationCenter.default.post(
            name: CourtNotificationAction.apnsTokenUpdatedNotificationName,
            object: nil,
            userInfo: [
                "apnsToken": token,
                "apnsEnvironment": environment,
            ]
        )
    }

    func recordVenueNavigation(venueId: String, bookingDate: String?) {
        let nav = PendingVenuePushNavigation(venueId: venueId, bookingDate: bookingDate)
        pendingVenueNavigation = nav
        var userInfo: [String: Any] = ["venueId": venueId]
        if let bookingDate {
            userInfo["bookingDate"] = bookingDate
        }
        NotificationCenter.default.post(
            name: CourtNotificationAction.openVenueNotificationName,
            object: nil,
            userInfo: userInfo
        )
    }

    func consumePendingVenueNavigation() -> PendingVenuePushNavigation? {
        let nav = pendingVenueNavigation
        pendingVenueNavigation = nil
        return nav
    }
}

struct ParsedPushPayload: Equatable, Sendable {
    let venueId: String?
    let bookingDate: String?
    let selfTest: Bool

    static func parse(userInfo: [AnyHashable: Any]) -> ParsedPushPayload {
        let venueId = (userInfo["venueId"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let bookingDate = (userInfo["bookingDate"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let selfTest = (userInfo["selfTest"] as? Bool) ?? false
        return ParsedPushPayload(
            venueId: (venueId?.isEmpty == false) ? venueId : nil,
            bookingDate: (bookingDate?.isEmpty == false) ? bookingDate : nil,
            selfTest: selfTest
        )
    }
}

final class ZacksAppDelegate: NSObject, UIApplicationDelegate, UNUserNotificationCenterDelegate, @unchecked Sendable {
    static var currentApnsEnvironment: String {
        #if DEBUG
        let isDebug = true
        #else
        let isDebug = false
        #endif
        let provisioningData: Data? = Bundle.main
            .url(forResource: "embedded", withExtension: "mobileprovision")
            .flatMap { try? Data(contentsOf: $0) }
        return resolveApnsEnvironment(
            embeddedProvisioningData: provisioningData,
            isDebugBuild: isDebug
        )
    }

    /// Resolves the actual APNs environment from `embedded.mobileprovision`'s
    /// `Entitlements["aps-environment"]` so Development-signed Release builds report `"sandbox"`
    /// matching the sandbox APNs token iOS issues. App Store / TestFlight builds omit the embedded
    /// profile and fall back to the build configuration.
    static func resolveApnsEnvironment(
        embeddedProvisioningData: Data?,
        isDebugBuild: Bool
    ) -> String {
        if let data = embeddedProvisioningData,
           let start = data.range(of: Data("<?xml".utf8)),
           let end = data.range(of: Data("</plist>".utf8), in: start.lowerBound ..< data.endIndex) {
            let plistData = data[start.lowerBound ..< end.upperBound]
            if let plist = try? PropertyListSerialization.propertyList(
                from: plistData,
                options: [],
                format: nil
            ) as? [String: Any],
               let entitlements = plist["Entitlements"] as? [String: Any],
               let apsEnv = entitlements["aps-environment"] as? String {
                switch apsEnv.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
                case "development":
                    return "sandbox"
                case "production":
                    return "production"
                default:
                    break
                }
            }
        }
        return isDebugBuild ? "sandbox" : "production"
    }

    func application(
        _ application: UIApplication,
        didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]? = nil
    ) -> Bool {
        let center = UNUserNotificationCenter.current()
        center.delegate = self
        registerNotificationCategories(center: center)
        return true
    }

    private func registerNotificationCategories(center: UNUserNotificationCenter) {
        // options: [] runs silently in the background right from the lock screen.
        let pauseAction = UNNotificationAction(
            identifier: CourtNotificationAction.pauseDateActionID,
            title: "暂停该日提醒",
            options: []
        )
        let courtCategory = UNNotificationCategory(
            identifier: CourtNotificationAction.categoryID,
            actions: [pauseAction],
            intentIdentifiers: [],
            options: [.customDismissAction]
        )
        center.setNotificationCategories([courtCategory])
    }

    func application(
        _ application: UIApplication,
        didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data
    ) {
        let hexToken = deviceToken.map { String(format: "%02x", $0) }.joined()
        let env = Self.currentApnsEnvironment
        Task { @MainActor in
            PushEventBridge.shared.recordApnsToken(hexToken, environment: env)
        }
    }

    func application(
        _ application: UIApplication,
        didFailToRegisterForRemoteNotificationsWithError error: Error
    ) {
        // Simulator and unauthorized devices naturally land here; ignore quietly.
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification
    ) async -> UNNotificationPresentationOptions {
        [.banner, .sound, .list]
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse
    ) async {
        let parsed = ParsedPushPayload.parse(userInfo: response.notification.request.content.userInfo)
        if response.actionIdentifier == CourtNotificationAction.pauseDateActionID,
           let bookingDate = parsed.bookingDate {
            await handleBackgroundDatePause(bookingDate: bookingDate)
            return
        }
        if response.actionIdentifier == UNNotificationDefaultActionIdentifier,
           let venueId = parsed.venueId,
           venueId != "self_test" {
            await MainActor.run {
                PushEventBridge.shared.recordVenueNavigation(
                    venueId: venueId,
                    bookingDate: parsed.bookingDate
                )
            }
        }
    }

    private func handleBackgroundDatePause(bookingDate: String) async {
        final class TaskTokenBox: @unchecked Sendable {
            var id: UIBackgroundTaskIdentifier = .invalid
        }
        let tokenBox = TaskTokenBox()
        await MainActor.run {
            tokenBox.id = UIApplication.shared.beginBackgroundTask(withName: "zacks.pauseDateFromPush") {
                let activeID = tokenBox.id
                tokenBox.id = .invalid
                if activeID != .invalid {
                    UIApplication.shared.endBackgroundTask(activeID)
                }
            }
        }

        let config = AppConfig.load()
        let keychain = KeychainSessionStore(
            accessGroup: config.keychainAccessGroup,
            legacyAccessGroup: config.appGroupID
        )
        let coordinator = AuthSessionCoordinator(store: keychain, appGroupID: config.appGroupID)
        let client = URLSessionTennisAPIClient(baseURL: config.apiBaseURL, authCoordinator: coordinator)
        if let updated = try? await client.updateDatePauses(action: "pause", dates: [bookingDate]) {
            await MainActor.run {
                NotificationCenter.default.post(
                    name: CourtNotificationAction.datePausesUpdatedNotificationName,
                    object: nil,
                    userInfo: [
                        "serverDate": updated.serverDate,
                        "pausedDates": updated.pausedDates,
                    ]
                )
            }
        }

        await MainActor.run {
            let activeID = tokenBox.id
            tokenBox.id = .invalid
            if activeID != .invalid {
                UIApplication.shared.endBackgroundTask(activeID)
            }
        }
    }
}
