import CoreLocation
import CoreWLAN
import Foundation

// Prints the current Wi-Fi SSID to stdout. macOS only reveals the SSID to
// apps that have Location Services permission, so we request that first.
//
// Exit codes: 0 = SSID printed, 1 = not on Wi-Fi / no SSID,
//             2 = location access denied, 3 = timed out waiting for the prompt.
final class Helper: NSObject, CLLocationManagerDelegate {
    let manager = CLLocationManager()

    func start() {
        manager.delegate = self
        let status = manager.authorizationStatus
        if status == .notDetermined {
            manager.requestWhenInUseAuthorization()
        } else {
            report(status)
        }
    }

    func locationManagerDidChangeAuthorization(_ manager: CLLocationManager) {
        let status = manager.authorizationStatus
        if status != .notDetermined { report(status) }
    }

    func report(_ status: CLAuthorizationStatus) {
        guard status == .authorizedAlways else {
            fail("location access denied", code: 2)
        }
        if let ssid = CWWiFiClient.shared().interface()?.ssid(), !ssid.isEmpty {
            print(ssid)
            exit(0)
        }
        fail("no ssid", code: 1)
    }
}

func fail(_ message: String, code: Int32) -> Never {
    FileHandle.standardError.write("\(message)\n".data(using: .utf8)!)
    exit(code)
}

// Only the very first run waits for the user to answer the permission prompt.
let timeout = Double(ProcessInfo.processInfo.environment["NETUSAGE_SSID_TIMEOUT"] ?? "") ?? 20
let helper = Helper()
helper.start()
DispatchQueue.main.asyncAfter(deadline: .now() + timeout) {
    fail("timeout", code: 3)
}
RunLoop.main.run()
