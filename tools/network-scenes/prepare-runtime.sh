#!/bin/zsh
# Assemble a relocatable, universal CPython using pinned upstream artifacts.
set -euo pipefail
cd "${0:A:h}"
mkdir -p .build
cd .build
base=https://github.com/astral-sh/python-build-standalone/releases/download/20261211/cpython-3.13.18%2B20261211
fetch() {
    if [[ ! -f "$1" ]]; then
        curl -fLsS --retry 2 --max-time 240 "$base-$2" -o "$1.part"
        mv "$1.part" "$1"
    fi
    echo "$3  $1" | /usr/bin/shasum -a 256 -c -
}
fetch arm64.tar.gz aarch64-apple-darwin-install_only_stripped.tar.gz 20f92cc152f5aa46ea47acace237833feb7c1b2a538e7845cca186aa69f99041
fetch x86_64.tar.gz x86_64-apple-darwin-install_only_stripped.tar.gz 55b6910ea46be6277d7076bae8a837f941907af146cba5327076a6d3e22d63ae
fetch licenses.tar.zst aarch64-apple-darwin-pgo%2Blto-full.tar.zst 7fd2e4d0fee46ba2d4d4d26aae9259fb3934a6da412c6e8bb4978eec3fea486b
scratch=$(mktemp -d "$PWD/runtime.XXXXXX")
trap 'rm -rf "$scratch"' EXIT
for cpu in arm64 x86_64; do
    mkdir "$scratch/$cpu"
    tar xzf "$cpu.tar.gz" -C "$scratch/$cpu" python/bin/python3.13 python/lib/python3.13
done
out="$scratch/Runtime"
lib=lib/python3.13
mkdir -p "$out/bin" "$out/$lib"
tar xf licenses.tar.zst -C "$out" --strip-components 1 python/licenses
rsync -a --exclude='*.so' --exclude=__pycache__ --exclude=site-packages --exclude='config-*' \
    --exclude=ensurepip --exclude=idlelib --exclude=tkinter --exclude=turtledemo --exclude=test \
    "$scratch/arm64/python/$lib/" "$out/$lib/"
for cpu in arm64 x86_64; do
    cp "$scratch/$cpu/python/$lib/_sysconfigdata__darwin_darwin.py" "$out/$lib/_luoshu_$cpu.py"
done
cat > "$out/$lib/_sysconfigdata__darwin_darwin.py" <<'PY'
import os
if os.uname().machine == 'arm64':
    from _luoshu_arm64 import build_time_vars
else:
    from _luoshu_x86_64 import build_time_vars
PY
(
    cd "$scratch/arm64/python"
    for binary in bin/python3.13 "$lib"/lib-dynload/*.so; do
        case ${binary:t} in _tkinter*|_xx*|_test*|_dbm*) continue;; esac
        lipo -create "$binary" "$scratch/x86_64/python/$binary" -output "$out/$binary"
        codesign --force --sign - "$out/$binary" 2>/dev/null
    done
)
"$out/bin/python3.13" -IB -c 'import ssl, socket, sysconfig, plistlib, fcntl, hashlib, concurrent.futures, urllib.request, subprocess, platform; print(platform.python_version(), ssl.OPENSSL_VERSION)'
if [[ -d Runtime ]]; then mv Runtime "$scratch/old"; fi
mv "$out" Runtime
