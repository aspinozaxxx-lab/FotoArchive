import XCTest

final class PhotosTests: XCTestCase {
    struct Settings: Decodable { let disposable: Bool; let password, pin: String }

    @MainActor
    func testSaveAndReadOriginal() throws {
        #if targetEnvironment(simulator) && FA_FIXTURE
        guard let url = Bundle(for: Self.self).url(forResource: "Fixture", withExtension: "json") else {
            throw XCTSkip("No fixture")
        }
        let configuration = try JSONDecoder().decode(Settings.self, from: Data(contentsOf: url))
        guard configuration.disposable else { throw XCTSkip("Requires a temporary CI simulator") }
        let app = XCUIApplication()
        app.launchArguments = ["--test-photos", "-AppleLanguages", "(en)", "-AppleLocale", "en_US"]
        app.launchEnvironment["FA_TMP_CERT"] = configuration.pin
        app.launchEnvironment["FA_TMP_PASSWORD"] = configuration.password
        app.launch()
        let system = XCUIApplication(bundleIdentifier: "com.apple.springboard")
        let answer = app.staticTexts["PhotoKitResult"]
        for _ in 0..<45 {
            if answer.exists && answer.label != "Preparing" {
                print("PhotoKit result", answer.label)
                XCTAssertEqual(answer.label, "OK")
                return
            }
            let alert = system.alerts.firstMatch
            if alert.exists {
                let labels = alert.buttons.allElementsBoundByIndex.map(\.label)
                print("Photos alert", labels)
                let button = alert.buttons.matching(NSPredicate(format:
                    "label CONTAINS[c] 'Full Access' OR label == 'Allow Access to All Photos' OR label == 'Allow' OR label CONTAINS[c] 'полный доступ'")).firstMatch
                if button.exists { button.tap() }
            }
            Thread.sleep(forTimeInterval: 0.6)
        }
        XCTFail("No PhotoKit round-trip result")
        #else
        throw XCTSkip("Disposable simulator required")
        #endif
    }
}
