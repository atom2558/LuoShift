#!/bin/zsh
set -euo pipefail
cd "${0:A:h}/../../packaging/macos"
mkdir -p .build
dir=$(mktemp -d "$PWD/.build/visual.XXXXXX")
app="$dir/Preview.app/Contents"
unset LUOSHU_LANGUAGE
mkdir -p "$app/MacOS" "$app/Resources"
sed '/^if CommandLine.arguments.count == 3/,$d' ../../apps/macos/Sources/main.swift > "$dir/main.swift"
sed '/^let application = NSApplication.shared/,$d; s/^private //' ../../apps/macos/Sources/RecoveryTool.swift > "$dir/RecoveryPreview.swift"
echo 'try verifyAndRender()' >> "$dir/main.swift"
cp ../../apps/macos/assets/{AppIcon.icns,MenuBar.svg} ../../platforms/macos/*.py "$app/Resources/"
cp -R ../../shared/locales/macos/*.lproj .build/Runtime "$app/Resources/"
cp -R ../../output/network-scenes/络枢.app/Contents/Frameworks "$app/"
cp ../../output/network-scenes/络枢.app/Contents/Info.plist "$app/Info.plist"
plutil -replace CFBundleIdentifier -string local.cofl.luoshu-smoke "$app/Info.plist"
if [[ -d /Applications/Xcode.app ]]; then export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer; fi
xcrun swiftc -sdk "$(xcrun --show-sdk-path)" -target "$(uname -m)-apple-macosx13.0" -swift-version 5 \
  -module-cache-path "$PWD/.build/module-cache-xcode" "$dir/main.swift" ../../apps/macos/Sources/{Localization,AppRoutingView,Workspace}.swift ../../platforms/macos/Sources/{EngineRunner,ProxyPreferences,ProxyTypes,NetworkOperations,NetworkDNSAccess,SessionAuthorization,NetworkAccess,NetworkApproval}.swift \
  -framework SystemConfiguration -framework Security -framework ServiceManagement "$dir/RecoveryPreview.swift" ../../tests/macos/WorkspaceSmoke.swift -o "$app/MacOS/NetworkScenes"
"$app/MacOS/NetworkScenes" --data-dir "$dir/isolated-test"
mkdir -p ../../output/verification/0.5.0-rc.2
ditto "$dir/screens" ../../output/verification/0.5.0-rc.2/screens
rm -rf "$dir"
