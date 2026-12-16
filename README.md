<p align="center"><img src="apps/macos/assets/network-scenes-icon.png" width="116" alt="LuoShift"></p>

# LuoShift · 络枢

**Keep Wi-Fi online while reaching a private network over Ethernet.** Save network settings as profiles, review exactly what will change, and check whether the services you need respond.

[简体中文](docs/zh-Hans.md) · [繁體中文](docs/zh-Hant.md) · [English](docs/en.md) · [日本語](docs/ja.md)

[Website](https://luoshift.coflhub.com/) · [Free Mac download](https://github.com/zcofl/LuoShift/releases/tag/v0.5.0-rc.2) · [Contribute](CONTRIBUTING.md) · [Security](SECURITY.md)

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
