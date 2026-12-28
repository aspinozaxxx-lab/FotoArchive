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
           for k, group in devices.items() if "iOS-" in k for d in group if d["name"].startswith("iPhone")]
print(max(all_ids)[2])')
echo "Testing $sim"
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
