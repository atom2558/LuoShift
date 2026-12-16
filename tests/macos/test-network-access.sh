#!/bin/zsh
# Offline smoke tests only. No registration, privileged calls or system writes.
set -euo pipefail
cd "${0:A:h}/../../packaging/macos"
if [[ -d /Applications/Xcode.app ]]; then export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer; fi
mkdir -p .build
dir=$(mktemp -d "$PWD/.build/bridge-smoke.XXXXXX")
trap 'rm -rf "$dir"' EXIT
compile_swift() {
  xcrun swiftc -sdk "$(xcrun --show-sdk-path)" -target "$(uname -m)-apple-macosx13.0" -swift-version 5 \
    -module-cache-path "$PWD/.build/module-cache-xcode" -D LUOSHU_ACCESS_TEST "$@"
}
shared=(../../platforms/macos/Sources/{NetworkOperations,ProxyTypes,NetworkDNSAccess}.swift ../../tests/macos/NetworkAccessSmoke.swift)
compile_swift -D LUOSHU_DAEMON "${shared[@]}" ../../platforms/macos/Sources/{ProxyPreferences,NetworkDaemon}.swift -o "$dir/daemon"
"$dir/daemon"
compile_swift -D LUOSHU_BRIDGE_TEST -D LUOSHU_HELPER ../../platforms/macos/Sources/EngineRunner.swift ../../apps/macos/Sources/Localization.swift ../../tests/macos/BridgeSmoke.swift -o "$dir/bridge"
"$dir/bridge"
compile_swift ../../platforms/macos/Sources/NetworkDNSAccess.swift ../../tests/macos/DNSAccessSmoke.swift -o "$dir/receipt"
"$dir/receipt"
compile_swift -D LUOSHU_DAEMON ../../platforms/macos/Sources/NetworkDNSAccess.swift ../../tests/macos/DNSAccessSmoke.swift -o "$dir/lease"
"$dir/lease"
compile_swift -D LUOSHU_HELPER "${shared[@]}" ../../platforms/macos/Sources/{EngineRunner,NetworkAccess,SessionAuthorization}.swift ../../apps/macos/Sources/Localization.swift -o "$dir/client"
"$dir/client"
