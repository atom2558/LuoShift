#!/bin/zsh
set -euo pipefail
cd "${0:A:h}"
dir=$(mktemp -d "$PWD/.build/visual.XXXXXX")
app="$dir/Preview.app/Contents"
unset LUOSHU_LANGUAGE
mkdir -p "$app/MacOS" "$app/Resources"
sed '/^if CommandLine.arguments.count == 3/,$d' Sources/main.swift > "$dir/main.swift"
sed '/^let application = NSApplication.shared/,$d; s/^private //' Sources/RecoveryTool.swift > "$dir/RecoveryPreview.swift"
echo 'try verifyAndRender()' >> "$dir/main.swift"
cp assets/AppIcon.icns assets/MenuBar.svg *.py "$app/Resources/"
cp -R Resources/*.lproj .build/Runtime "$app/Resources/"
cp -R ../../output/network-scenes/络枢.app/Contents/Frameworks "$app/"
cp ../../output/network-scenes/络枢.app/Contents/Info.plist "$app/Info.plist"
plutil -replace CFBundleIdentifier -string local.cofl.luoshu-smoke "$app/Info.plist"
if [[ -d /Applications/Xcode.app ]]; then export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer; fi
xcrun swiftc -sdk "$(xcrun --show-sdk-path)" -target "$(uname -m)-apple-macosx13.0" -swift-version 5 \
  -module-cache-path "$PWD/.build/module-cache-xcode" "$dir/main.swift" Sources/{Localization,EngineRunner,AppRoutingView,Workspace,ProxyPreferences,ProxyTypes,NetworkOperations,NetworkDNSAccess,SessionAuthorization,NetworkAccess,NetworkApproval}.swift \
  -framework SystemConfiguration -framework Security -framework ServiceManagement "$dir/RecoveryPreview.swift" Tests/WorkspaceSmoke.swift -o "$app/MacOS/NetworkScenes"
"$app/MacOS/NetworkScenes" --data-dir "$dir/isolated-test"
mkdir -p ../../output/verification/0.5.0-rc.1
ditto "$dir/screens" ../../output/verification/0.5.0-rc.1/screens
rm -rf "$dir"
