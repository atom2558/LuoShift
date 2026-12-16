<p align="center"><img src="apps/macos/assets/network-scenes-icon.png" width="92" alt=""></p>

# LuoShift · 络枢

**Use Wi-Fi for the internet and Ethernet for your office network on Mac.** Save routes, proxy settings and VPN actions in a profile. Preview the changes before you switch.

[Download for macOS 13+](https://github.com/zcofl/LuoShift/releases/tag/v0.5.0-rc.2) · [Setup guides](https://luoshift.coflhub.com/en/guides/) · [Website](https://luoshift.coflhub.com/) · [Windows source preview](packaging/windows/BUILD.md)

[简体中文](docs/zh-Hans.md) · [繁體中文](docs/zh-Hant.md) · [English](docs/en.md) · [日本語](docs/ja.md)

![LuoShift for Mac showing an example network profile](docs/media/demo.gif)

[Watch the MP4](https://luoshift.coflhub.com/assets/demo/en/demo.mp4) · Native Mac test screens with sample data. The demo illustrates the interface without changing a live network.

## Install on Mac

For a fresh install with Homebrew, use the project tap to install the release candidate and its recovery app.

```sh
brew install --cask zcofl/tap/luoshift
```

Prefer a manual install? [Verify the signed ZIP and copy both apps](docs/en.md). If you installed manually before, keep using the ZIP for upgrades. Resolve pending recovery, quit the old copy and back up your settings before replacing it. Avoid installing two copies.

**First try** · In Overview, create a profile with **+**, leave VPN and proxy on **Keep** and save. Open **Review & Switch…** to inspect the plan, then cancel to leave your connection unchanged.

## A profile for the office

Suppose a wired connection reaches a private application, while Wi-Fi provides internet access. In LuoShift, prioritize Wi-Fi, specify the approved IPv4 destination and wired gateway, and keep your existing VPN unchanged. Review the proposed routes, proxy settings and permissions. After switching, test the service and check its actual connection in your business app. At the end of the day, undo the changes you made.

Use only networks and services you are authorized to manage. Routes affect all ports on a host. Switching networks can interrupt remote sessions. Have local access and a recovery plan before testing.

## Release candidate · 0.5.0 RC 2

| Platform | Availability | Start here |
| --- | --- | --- |
| macOS 13+ · Apple silicon and Intel | Universal Developer ID signed and notarized ZIP with a separate recovery app. Both architectures are included. Test on your hardware before relying on it. | [First run](docs/en.md) · [Full guide in Chinese](apps/macos/README.md) · [Build](packaging/macos/BUILD.md) |
| Windows 11 x64 | Source preview only. Build and verify on a test PC. Feature and recovery behavior differ from macOS. | [Guide in Chinese](apps/windows/README.md) · [Build](packaging/windows/BUILD.md) |

LuoShift works with VPN clients you already use. Bring your own access, profiles and credentials. Third-party clients handle sign-in and verification. Some tunnels can only be observed. LuoShift does not supply VPN servers or import VPN keys.

- **Profiles** combine network preferences, single-host IPv4 routes, proxy settings and supported VPN actions.
- **Checks** probe HTTP, HTTPS or SSH destinations you choose. A response alone cannot verify login or every app’s network path.
- **Recovery** helps undo managed changes. On Mac, normal quit preserves current VPN connections. Explicit full recovery may require authentication.
- **Mac integrations** include selected app routing through compatible third-party proxy controllers. Behavior depends on the client, its permissions and the network policy.

## Help improve LuoShift

[Report a bug, client compatibility or feature request](https://github.com/zcofl/LuoShift/issues/new/choose) · [Roadmap](ROADMAP.md) · [Good first issues](https://github.com/zcofl/LuoShift/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22) · [Contributing](CONTRIBUTING.md)

Reports in English, 简体中文, 繁體中文 and 日本語 are welcome. Describe the outcome with fictional examples. Keep logs, addresses, profiles and credentials private. [Report security issues privately](SECURITY.md).

## Repository layout

| Directory | Responsibility |
| --- | --- |
| [core](core/README.md) | Rust decisions for profiles, routing, VPN, proxy, diagnostics and recovery |
| [apps/macos](apps/macos) and [apps/windows](apps/windows) | Native interfaces, application entry points and artwork |
| [platforms](platforms) | Network discovery, configuration storage, permissions, OS writes and rollback |
| [shared](shared/README.md) | Locales, normalized decision schemas and synthetic cases |
| [packaging](packaging) | Per-platform builds, installation and distribution |
| [tests](tests) | Native and integration checks. Rust unit tests live with their modules. |

Automatic recovery does not reconnect a VPN that would require a new login. Explicit recovery can request reconnection. The platform verifies ownership before it applies a decision.

## Develop locally

Both native clients use a [shared Rust core](core/README.md) to validate check targets, choose connection requirements and calculate requested VPN and proxy TUN states. An automatic localhost check now runs even when the Mac or PC is offline, unless an explicit dependency or route takes precedence. Each platform handles its own network changes and recovery.

The Mac client uses Swift and a bundled Python runtime. Install Rust 1.84+ with rustup before building. On a Mac with Xcode, build a local test copy without developer credentials.

```sh
rustup target add aarch64-apple-darwin x86_64-apple-darwin
unset LUOSHU_SIGN_IDENTITY LUOSHU_NOTARY_PROFILE
zsh packaging/macos/prepare-runtime.sh
zsh packaging/macos/build.sh
```

The runtime script downloads pinned dependencies. The app is built under `output/network-scenes/`. Local builds do not provide the official release signature. Run the [isolated tests](CONTRIBUTING.md) before trying any network changes.

Windows uses WinForms and .NET 10. See the [Windows build instructions](packaging/windows/BUILD.md) for the native launcher and recovery components. Some internal names retain the original spelling for compatibility.

## Licensing

Project source code is available under the [MIT License](LICENSE). See [brand and artwork terms](BRAND.md) for the project names and icons. Third-party components retain their own terms. See [Mac runtime notices](packaging/macos/ThirdParty.md) and [YamlDotNet](packaging/windows/licenses/YamlDotNet.txt).
