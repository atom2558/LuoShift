#!/bin/zsh
set -euo pipefail
source_dir="${0:A:h}"
project_dir="${source_dir:h:h}"
final_app_dir="$project_dir/output/network-scenes/络枢.app"
final_recovery_dir="$project_dir/output/network-scenes/络枢恢复工具.app"
mkdir -p "$source_dir/.build" "${final_app_dir:h}"
build_root=$(/usr/bin/mktemp -d "$source_dir/.build/bundle.XXXXXX")
app_dir="$build_root/络枢.app"
backup_dir="$build_root/previous.app"
recovery_dir="$build_root/络枢恢复工具.app"
recovery_backup="$build_root/previous-recovery.app"
cleanup() {
    if [[ -d "$backup_dir" && ! -e "$final_app_dir" ]]; then
        mv "$backup_dir" "$final_app_dir"
    fi
    if [[ -d "$recovery_backup" && ! -e "$final_recovery_dir" ]]; then
        mv "$recovery_backup" "$final_recovery_dir"
    fi
    rm -rf "$build_root"
}
trap cleanup EXIT
mkdir -p "$app_dir/Contents/MacOS" "$app_dir/Contents/Resources"
if [[ -x /Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc ]]; then
    compiler=/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc
    sdk=/Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk
else
    compiler=$(/usr/bin/xcrun --find swiftc)
    sdk=$(/usr/bin/xcrun --show-sdk-path)
fi
identity="${LUOSHU_SIGN_IDENTITY:--}"
sign_binary() {
    local args=(--force --sign "$identity")
    if [[ "${1:t}" == LuoshuNetworkHelper ]]; then args+=(--identifier local.cofl.network-scenes.network-helper); fi
    if [[ "$identity" != "-" ]]; then args+=(--options runtime --timestamp); fi
    /usr/bin/codesign "${args[@]}" "$1"
}
compile_universal() {
    local name="$1" result="$2"
    shift 2
    for cpu in arm64 x86_64; do
        "$compiler" -sdk "$sdk" -target "$cpu-apple-macosx13.0" -O -swift-version 5 \
            -module-cache-path "$source_dir/.build/module-cache-xcode" "$@" -o "$build_root/$name-$cpu"
    done
    lipo -create "$build_root/$name-arm64" "$build_root/$name-x86_64" -output "$result/$name"
    lipo "$result/$name" -verify_arch arm64 x86_64
    sign_binary "$result/$name"
}
if [[ ! -x "$source_dir/.build/Runtime/bin/python3.13" ]]; then
    zsh "$source_dir/prepare-runtime.sh"
fi
runtime="$app_dir/Contents/Resources/Runtime"
mkdir -p "$runtime"
rsync -a --exclude=__pycache__ --exclude='*.pyc' "$source_dir/.build/Runtime/" "$runtime/"
for binary in "$runtime/bin/python3.13" "$runtime"/lib/python3.13/lib-dynload/*.so; do
    lipo "$binary" -verify_arch arm64 x86_64
    if [[ "$identity" != "-" ]]; then sign_binary "$binary"; fi
    codesign --verify --strict "$binary"
done
# Source tests use the host build. All app bundles carry the same signed universal library.
core="$project_dir/core"
library=libluoshift_core.dylib
frameworks="$app_dir/Contents/Frameworks"
mkdir -p "$frameworks"
export MACOSX_DEPLOYMENT_TARGET=13.0
for target in aarch64-apple-darwin x86_64-apple-darwin; do
    cargo build --manifest-path "$core/Cargo.toml" --locked --release --target-dir "$core/target" --target "$target"
done
cargo build --manifest-path "$core/Cargo.toml" --locked --release --target-dir "$core/target"
lipo -create "$core/target/"{aarch64,x86_64}"-apple-darwin/release/$library" -output "$frameworks/$library"
lipo "$frameworks/$library" -verify_arch arm64 x86_64
sign_binary "$frameworks/$library"
client="$project_dir/apps/macos"
platform="$project_dir/platforms/macos"
locales="$project_dir/shared/locales/macos"
src="$platform/Sources"
ui="$client/Sources"
mac="$app_dir/Contents/MacOS"
shared=("$src/NetworkOperations.swift" "$src/NetworkDNSAccess.swift" "$src/NetworkAccess.swift" "$src/SessionAuthorization.swift"
        "$src/ProxyTypes.swift" -framework Security -framework ServiceManagement -framework SystemConfiguration)
compile_universal LuoshuNetworkHelper "$mac" -D LUOSHU_DAEMON -framework SystemConfiguration -framework Security \
    "$src/NetworkOperations.swift" "$src/NetworkDNSAccess.swift" "$src/NetworkDaemon.swift" "$src/ProxyTypes.swift" "$src/ProxyPreferences.swift"
mkdir -p "$app_dir/Contents/Library/LaunchDaemons"
cp "$client/Resources/local.cofl.network-scenes.network-helper.plist" "$app_dir/Contents/Library/LaunchDaemons/"
compile_universal NetworkScenes "$mac" "${shared[@]}" "$src/NetworkApproval.swift" -framework AppKit -framework SwiftUI \
    "$ui/main.swift" "$ui/AppRoutingView.swift" "$src/ProxyPreferences.swift" "$src/EngineRunner.swift" "$ui/Localization.swift" "$ui/Workspace.swift"
compile_universal NetworkProxyRelay "$mac" "$src/ProxyRelay.swift"
cp "$src/ServiceHost.swift" "$build_root/main.swift"
compile_universal NetworkScenesService "$mac" -D LUOSHU_HELPER "$build_root/main.swift" "$ui/Localization.swift"
cp "$src/DNSService.swift" "$build_root/main.swift"
compile_universal LuoshuDNS "$mac" -D LUOSHU_HELPER -framework SystemConfiguration "$build_root/main.swift" "$ui/Localization.swift"
cp -R "$locales/"*.lproj "$app_dir/Contents/Resources/"
cp "$platform/engine_text.py" "$app_dir/Contents/Resources/"
cp "$platform/network_scenes.py" "$app_dir/Contents/Resources/network_scenes.py"
cp "$platform/app_routing.py" "$app_dir/Contents/Resources/app_routing.py"
cp "$platform/ghostty_adapter.py" "$app_dir/Contents/Resources/ghostty_adapter.py"
cp "$platform/session_recovery.py" "$app_dir/Contents/Resources/session_recovery.py"
cp "$platform/recovery_watchdog.py" "$app_dir/Contents/Resources/recovery_watchdog.py"
cp "$platform/network_dns.py" "$app_dir/Contents/Resources/network_dns.py"
cp "$platform/recovery_actions.py" "$app_dir/Contents/Resources/recovery_actions.py"
cp "$client/assets/"{AppIcon.icns,MenuBar.svg} "$app_dir/Contents/Resources/"
cp "$client/README.md" "$project_dir/output/network-scenes/使用说明.md"
cat > "$app_dir/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleIdentifier</key><string>local.cofl.network-scenes</string>
  <key>CFBundleName</key><string>络枢</string>
  <key>CFBundleDisplayName</key><string>络枢</string>
  <key>CFBundleExecutable</key><string>NetworkScenes</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleIconFile</key><string>AppIcon.icns</string>
  <key>CFBundleShortVersionString</key><string>0.5.0</string>
  <key>CFBundleVersion</key><string>5002</string>
  <key>CFBundleDevelopmentRegion</key><string>zh-Hans</string>
  <key>CFBundleLocalizations</key><array><string>zh-Hans</string><string>zh-Hant</string><string>en</string><string>ja</string></array>
  <key>LSApplicationCategoryType</key><string>public.app-category.utilities</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>LSUIElement</key><false/>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSAppleEventsUsageDescription</key><string>切换网络场景时请求系统管理员授权。</string>
</dict></plist>
PLIST
mkdir -p "$recovery_dir/Contents/MacOS" "$recovery_dir/Contents/Resources"
cp "$ui/RecoveryTool.swift" "$build_root/main.swift"
compile_universal LuoshuRecovery "$recovery_dir/Contents/MacOS" "${shared[@]}" -framework AppKit -framework SwiftUI \
    "$build_root/main.swift" "$src/EngineRunner.swift" "$ui/Localization.swift"
cp -R "$frameworks" "$recovery_dir/Contents/Frameworks"
cp -R "$runtime" "$recovery_dir/Contents/Resources/Runtime"
cp "$app_dir/Contents/MacOS/NetworkScenes" "$recovery_dir/Contents/MacOS/NetworkScenes"
cp "$app_dir/Contents/MacOS/NetworkProxyRelay" "$recovery_dir/Contents/MacOS/NetworkProxyRelay"
cp "$app_dir/Contents/MacOS/NetworkScenesService" "$recovery_dir/Contents/MacOS/NetworkScenesService"
cp "$app_dir/Contents/MacOS/LuoshuDNS" "$recovery_dir/Contents/MacOS/LuoshuDNS"
cp "$app_dir/Contents/Resources/"*.py "$recovery_dir/Contents/Resources/"
cp -R "$locales/"*.lproj "$recovery_dir/Contents/Resources/"
for language in zh-Hans zh-Hant en ja; do
    mv "$recovery_dir/Contents/Resources/$language.lproj/RecoveryInfo.strings" "$recovery_dir/Contents/Resources/$language.lproj/InfoPlist.strings"
done
cp "$client/assets/AppIcon.icns" "$recovery_dir/Contents/Resources/AppIcon.icns"
cat > "$recovery_dir/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleIdentifier</key><string>local.cofl.network-scenes.recovery-tool</string>
  <key>CFBundleName</key><string>络枢恢复工具</string>
  <key>CFBundleDisplayName</key><string>络枢恢复工具</string>
  <key>CFBundleExecutable</key><string>LuoshuRecovery</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleIconFile</key><string>AppIcon.icns</string>
  <key>CFBundleShortVersionString</key><string>0.5.0</string>
  <key>CFBundleVersion</key><string>5002</string>
  <key>CFBundleDevelopmentRegion</key><string>zh-Hans</string>
  <key>CFBundleLocalizations</key><array><string>zh-Hans</string><string>zh-Hant</string><string>en</string><string>ja</string></array>
  <key>LSApplicationCategoryType</key><string>public.app-category.utilities</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>LSUIElement</key><false/>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSAppleEventsUsageDescription</key><string>恢复网络时请求系统管理员授权。</string>
</dict></plist>
PLIST
sign_binary "$recovery_dir"
/usr/bin/codesign --verify --deep --strict "$recovery_dir"
mkdir -p "$app_dir/Contents/Helpers"
cp -R "$recovery_dir" "$app_dir/Contents/Helpers/络枢恢复工具.app"
sign_binary "$app_dir"
/usr/bin/codesign --verify --deep --strict "$app_dir"
if [[ -d "$final_app_dir" ]]; then
    mv "$final_app_dir" "$backup_dir"
fi
mv "$app_dir" "$final_app_dir"
if [[ -d "$final_recovery_dir" ]]; then
    mv "$final_recovery_dir" "$recovery_backup"
fi
mv "$recovery_dir" "$final_recovery_dir"
print -r -- "$final_app_dir"
print -r -- "$final_recovery_dir"
