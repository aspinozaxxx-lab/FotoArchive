#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
if [[ -n "${CI:-}" && -d /Applications/Xcode_26.3.app ]]; then
    export DEVELOPER_DIR=/Applications/Xcode_26.3.app/Contents/Developer
fi
xcodebuild -version
plutil -lint Info.plist
sim=$(xcrun simctl list devices available -j | python3 -c '
import sys, json
devices = json.load(sys.stdin)["devices"]
all_ids = [(int(k.split("iOS-")[1].split("-")[0]), "iPhone 15" == d["name"], d["udid"])
           for k, group in devices.items() if "iOS-" in k and int(k.split("iOS-")[1].split("-")[0]) <= 26 for d in group if d["name"].startswith("iPhone")]
print(max(all_ids)[2])')
echo "Testing $sim"
if [[ "${FA_INTEGRATION:-0}" == 1 ]]; then
    ready="FotoArchiveTests/Fixture.json"
    ui="FotoArchiveUITests/Fixture.json"
    [[ ! -e "$ready" && ! -e "$ui" ]] || { echo "Remove the previous test fixture before running"; exit 1; }
    (umask 077; export PYTHONPATH=..; exec python3 fixture.py "$ready") &
    pid=$!
    trap 'kill "$pid" 2>/dev/null || true; wait "$pid" || true; rm -f "$ready" "$ui"' EXIT
    for i in {1..60}; do
        kill -0 "$pid" || exit 1
        [[ -s "$ready" ]] && break
        sleep 1
    done
    [[ -s "$ready" ]] || exit 1
    cp "$ready" "$ui"
fi
dd=$(mktemp -d)
build=(xcodebuild -project FotoArchive.xcodeproj -scheme FotoArchive -derivedDataPath "$dd" -quiet)
xcrun simctl boot "$sim" 2>/dev/null || xcrun simctl bootstatus "$sim" -b
app="$dd/Build/Products/Debug-iphonesimulator/FotoArchive.app"
testargs=(-destination "id=$sim" -configuration Debug 'SWIFT_ACTIVE_COMPILATION_CONDITIONS=$(inherited) FA_FIXTURE')
"${build[@]}" "${testargs[@]}" build-for-testing
bid=$(plutil -extract CFBundleIdentifier raw "$app/Info.plist")
set +e
xcodebuild -project FotoArchive.xcodeproj -scheme FotoArchive -derivedDataPath "$dd" "${testargs[@]}" \
    -only-testing:FotoArchiveTests -parallel-testing-enabled NO -resultBundlePath "$dd/Tests.xcresult" test-without-building 2>&1 \
    | grep -E '^Test Suite|^Test Case|[Ee]rror:|FAILED|failed|Fatal error|unexpected|signal|Executed|timed out|XCTAssert|TEST |test server|Test session'
status=${PIPESTATUS[0]}
set -e
if [[ "$status" != 0 ]]; then
    xcrun xcresulttool get test-results summary --path "$dd/Tests.xcresult" || true
    exit "$status"
fi
xcrun xcresulttool get test-results summary --path "$dd/Tests.xcresult" | python3 -c '
import json, sys
data=json.load(sys.stdin)
print("Passed",data["passedTests"],"skipped",data["skippedTests"])
assert data["passedTests"] >= int(sys.argv[1])' "$((2 + ${FA_INTEGRATION:-0}))"
if [[ -n "${CI:-}" && "${FA_INTEGRATION:-0}" == 1 ]]; then
    folder=$(xcrun simctl get_app_container "$sim" "$bid" data)
    for screen in Login Gallery Viewer Transfer; do
        sips --resampleWidth 460 "$folder/Documents/$screen.png" --out "$RUNNER_TEMP/FotoArchive$screen.png"
    done
fi
xcrun simctl install "$sim" "$app"
result=$(xcrun simctl launch --terminate-running-process "$sim" "$bid")
echo "$result"
sleep 14
kill -0 "${result##* }"
xcrun simctl io "$sim" screenshot "$dd/start.png"
if [[ -n "${CI:-}" ]]; then sips --resampleWidth 460 "$dd/start.png" --out "$RUNNER_TEMP/FotoArchiveLaunch.png"; fi
echo "Launch screenshot in $dd/start.png"
if [[ "${GITHUB_ACTIONS:-}" == true && "${RUNNER_ENVIRONMENT:-}" == github-hosted && "${FA_INTEGRATION:-0}" == 1 ]]; then
set +e
xcodebuild -project FotoArchive.xcodeproj -scheme FotoArchive -derivedDataPath "$dd" "${testargs[@]}" \
    -only-testing:FotoArchiveUITests -parallel-testing-enabled NO -resultBundlePath "$dd/UI.xcresult" test-without-building 2>&1 \
    | grep -E '^Test Suite|^Test Case|[Ee]rror:|FAILED|failed|Fatal error|unexpected|signal|Executed|timed out|XCTAssert|TEST |test server|Test session|Photos alert|PhotoKit result'
status=${PIPESTATUS[0]}
set -e
if [[ "$status" != 0 ]]; then
    xcrun xcresulttool get test-results summary --path "$dd/UI.xcresult" || true
    exit "$status"
fi
xcrun xcresulttool get test-results summary --path "$dd/UI.xcresult" | python3 -c '
import json, sys
data=json.load(sys.stdin)
print("Passed",data["passedTests"],"skipped",data["skippedTests"])
assert data["passedTests"] >= int(sys.argv[1])' "$((0 + ${FA_INTEGRATION:-0}))"
fi
"${build[@]}" -destination 'generic/platform=iOS' -configuration Release CODE_SIGNING_ALLOWED=NO build
