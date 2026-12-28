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
    [[ ! -e "$ready" ]] || { echo "Remove the previous test fixture before running"; exit 1; }
    umask 077
    PYTHONPATH=.. python3 fixture.py "$ready" &
    pid=$!
    trap 'kill "$pid" 2>/dev/null || true; wait "$pid" || true; rm -f "$ready"' EXIT
    for i in {1..60}; do
        kill -0 "$pid" || exit 1
        [[ -s "$ready" ]] && break
        sleep 1
    done
    [[ -s "$ready" ]] || exit 1
fi
dd=$(mktemp -d)
build=(xcodebuild -project FotoArchive.xcodeproj -scheme FotoArchive -derivedDataPath "$dd" -quiet)
"${build[@]}" -destination 'generic/platform=iOS' -configuration Release CODE_SIGNING_ALLOWED=NO build
xcrun simctl boot "$sim" 2>/dev/null || xcrun simctl bootstatus "$sim" -b
"${build[@]}" -destination "id=$sim" -parallel-testing-enabled NO -configuration Debug test
app="$dd/Build/Products/Debug-iphonesimulator/FotoArchive.app"
bid=$(plutil -extract CFBundleIdentifier raw "$app/Info.plist")
xcrun simctl install "$sim" "$app"
xcrun simctl launch "$sim" "$bid"
sleep 3
xcrun simctl io "$sim" screenshot "$dd/start.png"
if [[ -n "${CI:-}" ]]; then cp "$dd/start.png" "$RUNNER_TEMP/FotoArchiveLogin.png"; fi
echo "Launch screenshot in $dd/start.png"
