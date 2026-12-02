import Foundation
import CryptoKit
import UIKit
import UserNotifications

nonisolated struct PushDeviceRequest: Encodable {
    let deviceID: String
    let token: String
    let bundleID: String
    let environment: String
}

nonisolated struct PushDeviceResponse: Decodable {
    let registrationID: String
    let created: Bool
}

/// Bundle-configured APNs bridge. Registration stays contextual, while delivered
/// alerts open the exact Agent OS object named by their deep link.
@MainActor
final class PushRegistration: NSObject, UIApplicationDelegate, UNUserNotificationCenterDelegate {
    private static let deviceIDKey = "agentos.push.deviceID"
    private static let notificationActions: [(category: String, title: String)] = [
        ("AGENTOS_REVIEW", "Review"),
        ("AGENTOS_REVISE", "Revise"),
        ("AGENTOS_DEFER", "Defer"),
        ("AGENTOS_RESUME", "Resume"),
        ("AGENTOS_VIEW_RESULT", "View result"),
    ]
    private var settings: SettingsStore?

    static var isEnabledInBundle: Bool {
        let value = Bundle.main.object(forInfoDictionaryKey: "AgentOSAPNsEnabled")
        return (value as? Bool) == true || (value as? String)?.uppercased() == "YES"
    }

    var isEnabled: Bool { Self.isEnabledInBundle }

    func configure(settings: SettingsStore) {
        self.settings = settings
        guard isEnabled else { return }
        let notificationCenter = UNUserNotificationCenter.current()
        notificationCenter.delegate = self
        notificationCenter.setNotificationCategories(Set(
            Self.notificationActions.map { item in
                UNNotificationCategory(
                    identifier: item.category,
                    actions: [UNNotificationAction(
                        identifier: "AGENTOS_OPEN",
                        title: item.title,
                        // No Approve action exists here, and this action
                        // never calls an answer/approval/resume endpoint —
                        // it only opens the app on the exact deep link.
                        // .foreground + .authenticationRequired: every
                        // notification action requires the device to be
                        // unlocked and the app foregrounded before anything
                        // (even navigation) happens.
                        options: [.foreground, .authenticationRequired]
                    )],
                    intentIdentifiers: []
                )
            }
        ))
        Task {
            let status = await notificationCenter
                .notificationSettings().authorizationStatus
            if status == .authorized || status == .provisional || status == .ephemeral {
                settings.pushRegistrationStatus = .registering
                UIApplication.shared.registerForRemoteNotifications()
            }
        }
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler:
            @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        completionHandler([.banner, .list, .sound])
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping @Sendable () -> Void
    ) {
        let rawLink = response.notification.request.content.userInfo["deep_link"] as? String
        Task { @MainActor in
            guard let rawLink, let url = URL(string: rawLink) else {
                completionHandler()
                return
            }
            UIApplication.shared.open(url, options: [:]) { _ in
                completionHandler()
            }
        }
    }

    func application(_ application: UIApplication,
                     didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data) {
        guard isEnabled else { return }
        guard let settings, let client = settings.makeClient() else {
            self.settings?.pushRegistrationStatus = .failed(
                "Connect this device to Agent OS, then try notification setup again.")
            return
        }
        guard let bundleID = Bundle.main.bundleIdentifier else {
            settings.pushRegistrationStatus = .failed(
                "This app build couldn’t finish notification setup. Install a newer build and try again.")
            return
        }
        let token = deviceToken.map { String(format: "%02x", $0) }.joined()
        let deviceID = stableDeviceID()
        let environment = Self.apnsEnvironment
        let body = PushDeviceRequest(deviceID: deviceID, token: token,
                                     bundleID: bundleID, environment: environment)
        let keyMaterial = "\(deviceID):\(bundleID):\(environment):\(token)"
        let idempotencyKey = SHA256.hash(data: Data(keyMaterial.utf8))
            .map { String(format: "%02x", $0) }.joined()
        Task {
            do {
                let _: PushDeviceResponse = try await client.post(
                    "push/devices", body: body, idempotencyKey: idempotencyKey,
                    agent: false)
                settings.pushRegistrationStatus = .ready
            } catch let error as APIError {
                settings.pushRegistrationStatus = .failed(error.message)
            } catch {
                settings.pushRegistrationStatus = .failed(
                    "Agent OS couldn’t finish notification setup. Check your connection and try again.")
            }
        }
    }

    func application(
        _ application: UIApplication,
        didFailToRegisterForRemoteNotificationsWithError error: Error
    ) {
        guard isEnabled else { return }
        settings?.pushRegistrationStatus = .failed(
            "This device couldn’t register with Apple for notifications. Try again.")
    }

    private func stableDeviceID() -> String {
        if let current = UserDefaults.standard.string(forKey: Self.deviceIDKey) {
            return current
        }
        let created = "ios-\(UUID().uuidString.lowercased())"
        UserDefaults.standard.set(created, forKey: Self.deviceIDKey)
        return created
    }

    private static var apnsEnvironment: String {
        let configured = Bundle.main.object(
            forInfoDictionaryKey: "AgentOSAPNsEnvironment") as? String
        return configured == "production" ? "production" : "sandbox"
    }
}
