#!/bin/zsh
# Offline smoke tests only. No registration, privileged calls or system writes.
set -euo pipefail
cd "${0:A:h}"
if [[ -d /Applications/Xcode.app ]]; then export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer; fi
mkdir -p .build
dir=$(mktemp -d "$PWD/.build/bridge-smoke.XXXXXX")
trap 'rm -rf "$dir"' EXIT
compile_swift() {
  xcrun swiftc -sdk "$(xcrun --show-sdk-path)" -target "$(uname -m)-apple-macosx13.0" -swift-version 5 \
    -module-cache-path "$PWD/.build/module-cache-xcode" -D LUOSHU_ACCESS_TEST "$@"
}
shared=(Sources/{NetworkOperations,ProxyTypes,NetworkDNSAccess}.swift Tests/NetworkAccessSmoke.swift)
compile_swift -D LUOSHU_DAEMON "${shared[@]}" Sources/{ProxyPreferences,NetworkDaemon}.swift -o "$dir/daemon"
"$dir/daemon"
compile_swift -D LUOSHU_BRIDGE_TEST -D LUOSHU_HELPER Sources/{EngineRunner,Localization}.swift Tests/BridgeSmoke.swift -o "$dir/bridge"
"$dir/bridge"
compile_swift Sources/NetworkDNSAccess.swift Tests/DNSAccessSmoke.swift -o "$dir/receipt"
"$dir/receipt"
compile_swift -D LUOSHU_DAEMON Sources/NetworkDNSAccess.swift Tests/DNSAccessSmoke.swift -o "$dir/lease"
"$dir/lease"
compile_swift -D LUOSHU_HELPER "${shared[@]}" Sources/{EngineRunner,Localization,NetworkAccess,SessionAuthorization}.swift -o "$dir/client"
"$dir/client"
