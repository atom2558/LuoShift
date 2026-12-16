#!/bin/zsh
# Only --notarize sends a signed package to Apple. The default is always local.
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1
cd "${0:A:h}"
out="${PWD:h:h}/output"
name=LuoShift-0.5.0-rc.2-macOS-universal
mode="${1:---local}"
case "$mode" in
    --local) label=local ;;
    --signed) label=signed ;;
    --notarize) label=notarized; : "${LUOSHU_NOTARY_PROFILE:?Supply a keychain profile for notarytool}" ;;
    *) echo 'Expected --local, --signed or --notarize' >&2; exit 2 ;;
esac
mkdir -p "$out/verification/0.5.0-rc.2" "$out/releases"
if [[ -d /Applications/Xcode.app ]]; then export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer; fi
work=$(mktemp -d "$PWD/.build/package.XXXXXX")
trap 'rm -rf "$work"' EXIT
folder="$work/$name"
mkdir -p "$folder"
apps=("络枢.app" "络枢恢复工具.app")
for item in "${apps[@]}"; do
    ditto "$out/network-scenes/$item" "$folder/$item"
    codesign --verify --deep --strict --all-architectures "$folder/$item"
    signature=$(codesign -dv --verbose=4 "$folder/$item" 2>&1)
    if [[ "$mode" != --local ]]; then
        [[ "$signature" == *'Authority=Developer ID Application:'* && "$signature" == *'runtime'* && "$signature" == *'Timestamp='* ]] || {
            echo "Missing Developer ID, hardened runtime or timestamp: $item" >&2; exit 1
        }
    else
        [[ "$signature" == *'Signature=adhoc'* ]] || { echo 'Use --signed for Developer ID packages' >&2; exit 1; }
    fi
done
cp ../../LICENSE "$folder/LICENSE"
rust_notices="$(rustc --print sysroot)/share/doc/rust/COPYRIGHT-library.html"
cp "$rust_notices" "$folder/Rust-COPYRIGHT-library.html"
cp ../../apps/macos/README.md "$folder/使用说明.md"
cp ThirdParty.md "$folder/第三方组件.md"
if [[ "$mode" == --local ]]; then
    echo "本地验收包，使用临时签名，未经 Apple 公证。请勿作为正式商品分发。\nLocal test build only. No Developer ID or notarization. Do not distribute.\n本機測試專用，未經正式簽署或公證，請勿散布。\nローカルテスト専用です。開発者による署名・公証はありません。再配布しないでください。" > "$folder/版本说明.txt"
elif [[ "$mode" == --signed ]]; then
    echo "Developer ID 签名候选包，尚未完成 Apple 公证。" > "$folder/版本说明.txt"
fi
runtime="$folder/络枢.app/Contents/Resources/Runtime/bin/python3.13"
# A hardened interpreter must exercise the signed library inside its own bundle.
# Import the packaged engine before unittest adds the source test directory.
"$runtime" -IB - "$folder/络枢.app/Contents/Resources" <<'PYTEST' 2>&1 | tee "$out/verification/0.5.0-rc.2/engine-tests.log"
from pathlib import Path
import sys
import unittest

resources = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(resources))
import network_scenes as engine

assert engine._core_path() == resources.parent / "Frameworks/libluoshift_core.dylib"
suite = unittest.defaultTestLoader.discover("../../tests/macos")
if not suite.countTestCases() or not unittest.TextTestRunner().run(suite).wasSuccessful():
    raise SystemExit(1)
PYTEST
if [[ "$mode" == --notarize ]]; then
    "$runtime" -IB ../../tests/macos/BundleSmoke.py "$folder"
    ditto -c -k --sequesterRsrc --keepParent "$folder" "$work/submission.zip"
    evidence="$out/verification/0.5.0-rc.2"
    (cd "$work"; shasum -a 256 submission.zip) > "$evidence/submission.sha256"
    xcrun notarytool submit "$work/submission.zip" --keychain-profile "$LUOSHU_NOTARY_PROFILE" --output-format json > "$evidence/submission.json"
    ticket=$(plutil -extract id raw "$evidence/submission.json")
    xcrun notarytool wait "$ticket" --keychain-profile "$LUOSHU_NOTARY_PROFILE" --output-format json > "$evidence/notary.json"
    [[ "$(plutil -extract status raw "$out/verification/0.5.0-rc.2/notary.json")" == Accepted ]]
    for item in "${apps[@]}"; do
        xcrun stapler staple "$folder/$item"
        xcrun stapler validate "$folder/$item"
        spctl --assess --type execute --verbose=2 "$folder/$item"
    done
fi
file="$name-$label.zip"
ditto -c -k --sequesterRsrc --keepParent "$folder" "$work/$file"
ditto -x -k "$work/$file" "$work/verify"
"$runtime" -IB ../../tests/macos/BundleSmoke.py "$work/verify/$name" | tee "$out/verification/0.5.0-rc.2/bundles-$label.log"
mv "$work/$file" "$out/releases/$file"
(cd "$out/releases"; shasum -a 256 "$file" > "$file.sha256"; shasum -a 256 -c "$file.sha256")
echo "$out/releases/$file"
