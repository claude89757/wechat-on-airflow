import Foundation
import UIKit
@preconcurrency import UserNotifications

enum CourtNotificationAction {
    static let categoryID = "COURT_ALERT"
    static let pauseDateActionID = "PAUSE_DATE"
    static let openVenueNotificationName = Notification.Name("zacks.ios.openVenueFromPush")
    static let apnsTokenUpdatedNotificationName = Notification.Name("zacks.ios.apnsTokenUpdated")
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
        return "sandbox"
        #else
        return "production"
        #endif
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
        NotificationCenter.default.post(
            name: CourtNotificationAction.apnsTokenUpdatedNotificationName,
            object: nil,
            userInfo: [
                "apnsToken": hexToken,
                "apnsEnvironment": Self.currentApnsEnvironment,
            ]
        )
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
                NotificationCenter.default.post(
                    name: CourtNotificationAction.openVenueNotificationName,
                    object: nil,
                    userInfo: ["venueId": venueId]
                )
            }
        }
    }

    private func handleBackgroundDatePause(bookingDate: String) async {
        let bgTaskID = await MainActor.run {
            UIApplication.shared.beginBackgroundTask(withName: "zacks.pauseDateFromPush")
        }
        defer {
            Task { @MainActor in
                if bgTaskID != .invalid {
                    UIApplication.shared.endBackgroundTask(bgTaskID)
                }
            }
        }
        let config = AppConfig.load()
        let keychain = KeychainSessionStore(accessGroup: config.appGroupID)
        let coordinator = AuthSessionCoordinator(store: keychain, appGroupID: config.appGroupID)
        let client = URLSessionTennisAPIClient(baseURL: config.apiBaseURL, authCoordinator: coordinator)
        _ = try? await client.updateDatePauses(action: "pause", dates: [bookingDate])
    }
}
