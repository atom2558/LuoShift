# Contributing to LuoShift

Useful contributions include VPN compatibility observations, recovery regressions, localized interface improvements and reproducible fixes. Reports in English, 简体中文, 繁體中文 or 日本語 are welcome.

## Report a compatibility issue

Search [existing issues](https://github.com/zcofl/LuoShift/issues) first. For vulnerabilities use [private reporting](SECURITY.md). For other problems, copy these prompts into a new issue.

- What did you want the profile to do?
- OS version, CPU architecture, app version, official or local build
- VPN or proxy client name and version, system-managed or observed tunnel
- Connection types involved, such as Ethernet and Wi-Fi
- Expected and observed behavior at preview, switch, service check and recovery
- Was the VPN already connected? Did sign-in remain intact after quitting?
- Minimal steps using fictional labels and reserved example addresses

Leave out account identifiers, company names, routes to real services, IP addresses, secrets, configuration exports and raw logs. A compatibility report describes a tested environment, not universal support for a vendor or protocol.

## Submit a change

1. Start a focused branch. Explain the user problem and keep unrelated changes separate.
2. Use synthetic data. Preserve existing settings, stable identifiers and recovery behavior. For UI changes check all four localizations including format placeholders.
3. Test in isolation. List the commands run, platform, results and anything you could not verify. For network changes include cancellation, failed authorization, loss of connectivity and rollback cases.
4. Keep credentials, package signing and privileged tests out of contributions and CI. Never run a live switch on a machine you can only reach over the connection being changed.
5. By submitting changes you agree to license your contributions under the [MIT License](LICENSE). Only submit work you have the right to license. No additional contributor agreement is required. Preserve required third-party notices. See [branding](BRAND.md) before distributing a fork.

### Shared decisions

Run `cargo test --locked --manifest-path core/Cargo.toml` with Rust 1.84+.
Update [the shared fixtures](shared/fixtures/probes.json) when behavior changes. Both clients consume these synthetic cases. See [the ABI and ownership boundaries](core/README.md).

### macOS

Run from the repository root on a Mac with Xcode. The runtime preparation step downloads the dependencies. Keep test bytecode outside signed application bundles.

```sh
rustup target add aarch64-apple-darwin x86_64-apple-darwin
cargo build --release --locked --manifest-path core/Cargo.toml --target-dir core/target
unset LUOSHU_SIGN_IDENTITY LUOSHU_NOTARY_PROFILE
zsh packaging/macos/prepare-runtime.sh
PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1 PYTHONPATH="$PWD/platforms/macos" packaging/macos/.build/Runtime/bin/python3.13 -B -m unittest discover -s tests/macos -p 'test_*.py'
zsh packaging/macos/build.sh
zsh tests/macos/test-network-access.sh
zsh tests/macos/test-ui.sh
```

See the [Mac build guide](packaging/macos/BUILD.md) for prerequisites and additional tests. Use a separate test account and an isolated network for live verification.

### Windows

With .NET 10, run the cross-platform logic checks from the repository root.

```sh
dotnet run --project tests/windows/Luoshu.LogicChecks.csproj
```

Native networking, recovery, installation and removal require a Windows test machine. See the [Windows build guide](packaging/windows/BUILD.md).

### Schema checks

With Python and jsonschema 4.18+ installed, run `python3 tests/check_contracts.py`. Keep the [profile example](shared/fixtures/profile.json) free of local interface identifiers and credentials. [Native CI](.github/workflows/checks.yml) covers both platform builds and offline checks. Signing identities are only used outside CI.
