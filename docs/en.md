# LuoShift · User guide

[Home](../README.md) · [简体中文](zh-Hans.md) · [繁體中文](zh-Hant.md) · [日本語](ja.md)

Use profiles to reach work services over private Ethernet while keeping Wi-Fi available for the internet. LuoShift is free and open source. Supply your own networks, VPN clients and accounts. Only change settings or test services you are authorized to manage.

[Setup guides](https://luoshift.coflhub.com/en/guides/) · [Report a bug or compatibility result](https://github.com/zcofl/LuoShift/issues/new/choose)

## Install the Mac release candidate

For a fresh install, the project Homebrew tap installs both the release candidate and the recovery app. If you installed manually, continue upgrading with the ZIP to avoid duplicate copies.

```sh
brew install --cask zcofl/tap/luoshift
```

### Manual installation

1. Download the [signed and notarized universal ZIP](https://github.com/zcofl/LuoShift/releases/tag/v0.5.0-rc.2) for macOS 13 or later, on Apple silicon or Intel. Check the filename and SHA-256 below before extracting. Stop if they differ or macOS cannot verify the developer.
2. When upgrading, quit the older copy and resolve pending recovery tasks. Back up `~/Library/Application Support/NetworkScenes/` privately. Run only one version at a time.
3. Copy **LuoShift** and **LuoShift Recovery** to Applications. Finder may show the names 络枢 and 络枢恢复工具. Open LuoShift and choose a language with the globe in the lower left.

## Try a profile without changing your network

Open **Overview** and press ⌘R. Create a profile with **+**, leave VPN and proxy actions on **Keep**, then save with ⌘S. **Review & Switch…** shows proposed changes. Cancel to leave the network untouched. In **Connectivity**, add a permitted HTTP, HTTPS or SSH endpoint and use **Run Checks**. A response does not establish that you are signed in.

## Use Ethernet and Wi-Fi together

1. Connect both adapters. In **Routes**, prioritize Wi-Fi and enter the approved private host IPv4 address and the actual wired gateway. A host route affects **all ports**. Avoid changing the network from a remote session that depends on it.
2. Leave an existing VPN on **Keep**. If a VPN is missing from the list, sign in through the original app, refresh and bind an identifiable external tunnel for verification if available. The app cannot dial an observed tunnel or import VPN keys. Recheck the binding after an address change.
3. If you need a local proxy, start the client first and review **Proxy Settings**. App routing requires a compatible controller and supported apps. Keep controller credentials private.
4. Save, review the proposed network order, routes and proxy settings, and confirm only the intended changes. Protected settings may require administrator approval. **Network Access** manages authorization options. Confirm the business app connects on the expected network, then check internet access separately.

## Undo and quit

On Mac, closing the window is not the same as quitting LuoShift or undoing a switch:

| If you want to… | Use this action | What happens |
| --- | --- | --- |
| Hide the window | Close the main window | LuoShift keeps running in the menu bar. Reopen the window from the menu bar or with ⌘0. |
| Exit LuoShift | Press ⌘Q | LuoShift keeps the current VPN connection state while cleaning up managed settings. macOS may ask for administrator approval. |
| Undo the last profile switch | **Network recovery → Undo Last Switch** | LuoShift attempts to return to the settings from before that switch. Turning off a routing option alone can leave previously applied routes in place. |
| Restore the network to before LuoShift took over | Choose an explicit full restore | This can change which VPNs are connected and may require VPN sign-in. |

If cleanup fails, keep the recovery record and retry later or use LuoShift Recovery. Finish any pending cleanup before switching profiles again.

## Windows 11 x64

0.5.0 RC 2 is a source preview on Windows. After building and verifying the complete installer on a test PC, open **Clients and adapters** and choose the interfaces. Select **Leave proxy unchanged** if appropriate. Choose **Save all → Preview → Switch**. Use **Undo this session** for the current session. Windows recovery and VPN behavior differ from Mac. See the [Windows guide](../apps/windows/README.md).

Keep profiles, logs, recovery files and private network addresses out of public reports. [Report a compatibility issue](../CONTRIBUTING.md) or [report a vulnerability privately](../SECURITY.md).

## Verify the Mac ZIP

Download the ZIP and its matching `.zip.sha256` file from the same release. In their folder, run the command below. Continue only if the ZIP is marked `OK`.

```sh
shasum -a 256 -c LuoShift-0.5.0-rc.2-macOS-universal-notarized.zip.sha256
```
