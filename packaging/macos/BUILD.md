# macOS 构建、验证和分发

在本目录执行命令。构建机需具备含 macOS SDK 的 Xcode 或兼容命令行工具，支持 arm64 和 x86_64 交叉编译。公证使用 Xcode 的 notarytool 和 stapler。最终用户无需安装 Python 或开发工具。开发环境另需 Rust 1.84+、Cargo 和以下两个编译目标。打包使用 rustup 工具链提供的 share/doc/rust/COPYRIGHT-library.html。

图标资源由 [B2 流环母版](../../apps/macos/assets/icon-generation.md) 导出。仅在修改图标时需要重新导出。

## 本地候选包

```zsh
rustup target add aarch64-apple-darwin x86_64-apple-darwin
unset LUOSHU_SIGN_IDENTITY LUOSHU_NOTARY_PROFILE
zsh prepare-runtime.sh
zsh build.sh
zsh ../../tests/macos/test-network-access.sh
zsh ../../tests/macos/test-ui.sh
zsh package.sh
```

1. 准备脚本从 [python-build-standalone 20261211](https://github.com/astral-sh/python-build-standalone/releases/tag/20261211) 下载固定版本，逐个验证 SHA-256 并保留许可。再次执行使用项目内缓存。更新时需同时复核两个架构、许可清单及系统最低版本。
2. 构建脚本为两个架构分别编译主程序与辅助程序，合并后签名。未提供签名身份时使用本地临时签名。输出在 `../../output/network-scenes/`，不会安装或替换应用程序目录里的副本。
3. 界面检查使用单独的测试入口、临时配置和模拟数据，不启动正式网络会话。截图写入 `../../output/verification/0.5.0-rc.2/screens/`。主窗口最小尺寸为 842 × 550 点。i18n/{zh-Hans,zh-Hant,en,ja}/ 内含各语言的原生界面。测试会检查四套文案键和占位符、语言偏好持久化、切换语言时保留未保存的用户内容，以及对保存场景名称的原样回读。
4. 打包脚本打开真实 ZIP 的解压副本，复核程序和内置扩展的两种架构、签名、版本、引擎文件、无私网默认配置、保存回读和独立恢复进程启动。测试中将 LaunchAgent 输出重定向到临时目录，并模拟 launchctl，不启动系统任务。只有全部通过才写入 `../../output/releases/`，同时生成 SHA-256 校验文件。

可选的本机只读检查会枚举接口和 VPN，使用隔离配置、手动代理模式、空检测目标。它不注册接管会话，不切换网络，也不会打印接口详情。

```zsh
/usr/bin/python3 -B ../../tests/macos/ReadOnlySmoke.py ../../output/network-scenes/络枢.app
```

在已装 Rosetta 的 Apple 芯片验证机上，可单独检查已打包的 x86_64 解释器与共享库调用。请使用构建目录中的运行时并保留环境变量，避免测试子进程把字节码缓存写入已签名应用，导致资源校验失败。

```zsh
app=../../output/network-scenes/络枢.app/Contents/Resources
arch -x86_64 "$app/Runtime/bin/python3.13" -IB -c 'import sys;sys.path.insert(0,sys.argv[1]);import network_scenes as e;assert e.probe_dependency(dict(url="http://localhost",dependency="auto"),{})=="always"' "$app"
```

## 网络授权与回归

`test-network-access.sh` 在独立目录启动内置解释器，检查读写入口、Swift 与 Python 之间的请求、批次校验、撤回和超时。通过固定返回值的脚本检查同一个 AppleScript 实例的复用、过期与取消。带管理员权限的正式脚本只编译。该测试需要能加载 macOS 标准 AppleScript 命令的本机环境。界面测试使用模拟注册状态，不接触真实的系统服务。

- 短时复用只由图形进程持有。相同应用的两次切换可使用同一个脚本，不向独立进程共享管理员凭据。相关约定见 [AppleScript 命令参考](https://developer.apple.com/library/archive/documentation/AppleScript/Conceptual/AppleScriptLangGuide/reference/ASLR_cmds.html) 的 do shell script。未建立桥接的自动恢复进程、命令行和独立测试目录保留原来的按次请求。
- 写入只接收本次子进程私有管道上的请求。提交前同时校验动作、参数和大小。服务只接受当前控制台用户、相同开发团队、限定标识的主应用或恢复工具。客户端也校验服务身份。服务不会执行调用方指定的可执行文件或脚本文本。临时 DNS 只接受本机回环地址和固定域名，普通用户进程写入就绪凭据。
- 只有首批操作在提交前确认服务不可用时才允许切换到临时授权。提交后断线、超时或接收到不明答复时保留待核验记录，禁止直接重放。用户取消时停止本次授权请求。无法确认服务已注销时停止卸载。
- [Apple 的注册要求](https://developer.apple.com/documentation/servicemanagement/smappservice/register%28%29) 要求管理员批准后台服务。本机 macOS SDK 的 `ServiceManagement.framework/Headers/SMAppService.h` 还要求包含 LaunchDaemon 的应用完成公证。服务清单位于主应用 `Contents/Library/LaunchDaemons/`。恢复工具不携带第二份清单。升级改变后台程序或清单时，应先在旧版注销，再在新版重新注册并核验状态。

### 在隔离 Mac 上完成的发行前验证

1. 准备可回退的测试线路，记录网卡顺序、代理原始值、IPv4 主机路由及 DNS。检查本地版只读、保存、首次变更、连续切换、超时、退出重开、关闭复用及取消。记录每次出现的管理员提示。VPN 登录提示单独计数。
2. 用已获授权的 Developer ID 完成签名和 Apple 公证后，安装到 /Applications。确认默认未注册。分别检查待批准、拒绝和允许。重启并再次切换，核对实际网络出口和系统提示次数。
3. 测试临时 DNS、原始代理恢复、客户端退出、注销、升级、异常中断、恢复工具以及恢复并卸载。确认网络设置回到记录值且后台服务已注销。分别验证 Apple 芯片与 Intel、最低支持版本和当前系统。

## Developer ID 和 Apple 公证

用环境变量 LUOSHU_SIGN_IDENTITY 提供已授权的 Developer ID Application 身份名称或指纹。构建脚本逐项签名，添加时间戳并开启强化运行时。不要提交私钥或应用专用密码。

```zsh
zsh build.sh
zsh package.sh --signed
```

仅在获准向 Apple 提交时，使用系统钥匙串中已有配置的名称设置 LUOSHU_NOTARY_PROFILE，再运行以下命令。该命令向 Apple 发送待审 ZIP。只有 Apple 返回 Accepted 后才会给两个应用附加票据、验证票据与 Gatekeeper、重新压缩并复验。公证结果写入 `output/verification/0.5.0-rc.2/notary.json`。如提交中断，先用 notarytool 核对历史和提交编号，避免重复提交。

```zsh
zsh package.sh --notarize
```

请核对 [Apple 的公证工作流](https://developer.apple.com/documentation/security/customizing-the-notarization-workflow)。分发前需在目标设备验证下载后的首次打开、退出恢复、独立恢复和卸载。公证结果不涵盖业务行为。
