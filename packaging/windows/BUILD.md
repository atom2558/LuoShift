# Windows 版构建与验收

LuoShift 是英语和日语显示名称。安装包使用 LuoShift 前缀，保留原 AppId、可执行文件名、目录名、语言资源标识及任务名，以便更新时识别旧配置和恢复任务。

## 本地回归

以下示例从仓库根目录运行。在其他目录中以绝对路径指定项目或打包脚本即可。需要 .NET 10 SDK、Rust stable 及 Cargo。MSBuild 通过 `packaging/windows/SharedCore.targets` 使用锁文件构建 `core/`。LogicChecks 按当前主机编译共享库，Windows 桌面目标为 `x86_64-pc-windows-msvc`，需要对应的 Rust 目标和 MSVC 链接器。逻辑测试使用 .NET 10、临时数据、模拟网卡和本机回环服务，不会切换真实网络。

```sh
dotnet run --project tests/windows/Luoshu.LogicChecks.csproj
dotnet build apps/windows/Luoshu.csproj -c Release -r win-x64
```

第二条需在 Windows x64 构建环境执行。在其他系统交叉编译时可附加 `-p:LuoShiftCorePath=/absolute/path/to/luoshift_core.dll`，使用同一提交预先构建的 Windows x64 DLL。此选项会跳过 Cargo，不能传入主机的动态库。仅编译无法验证传入 DLL 的运行兼容性。

第二条只构建 Windows 托管客户端和共享库，不能代替带本机启动器和独立恢复工具的安装包。非 Windows 系统无法验证 WinForms、Windows 网络 API、计划任务或安装卸载。

检测地址校验与探测依赖选择使用共享核心 ABI v1。测试覆盖凭据与异常端口、显式绑定优先、匹配路由优先、断网环境的自动回环检测。仅从应用程序目录加载动态库。缺失或版本不兼容时应提示重新安装，不使用备用校验逻辑。会话恢复和卸载路径不应依赖探测核心。

## 四语回归

Windows 桌面与跨平台逻辑检查共享嵌入式资源 shared/locales/windows/Translations.json。简体中文键对应繁体中文、英语、日语三列，使用相同的数字占位符。显示层单独转换动作值。不要改写配置中的历史动作名称、VPN 类型和检测状态。

1. 在已安装候选版本的 Windows 11 x64 测试机确认首次启动遵循系统界面语言，尝试语言菜单中的所有选项并重启。独立恢复工具按启动时的偏好显示，系统提供的对话框按钮、外部客户端消息及安装器语言独立于本设置。
2. 用测试配置在第二个场景修改名称、VPN 动作、令牌框和规则模式，再切换界面语言。确认当前场景、草稿、密码遮罩、表格选择、状态提示与快捷键可用。未保存时不要执行真实场景切换。
3. 对比旧配置加载及再次保存后的字段，在 100%、150%、200% 下检查语言下拉、窄屏换行、托盘、空表、复原工具与长提示。运行原生自测，保留窗口截图。跨平台逻辑检查不会执行 Windows 窗口用例。

## VPN 兼容性验收

系统来源分为当前用户与所有用户两个电话簿。参考 [Microsoft Get-VpnConnection](https://learn.microsoft.com/en-us/powershell/module/vpnclient/get-vpnconnection?view=windowsserver2025-ps)，程序仅取名称、作用域、隧道类型和连接状态。网卡枚举使用 .NET 接口属性和 [Microsoft Get-NetAdapter](https://learn.microsoft.com/en-us/powershell/module/netadapter/get-netadapter?view=windowsserver2025-ps) 返回的本地硬件信息。界面按系统返回的类型展示，不把某个协议名或品牌名等同于已经通过兼容性测试。

跨平台回归使用模拟网卡、模拟系统 VPN 清单、临时配置及回环服务，不会运行 rasdial 或第三方客户端。新增的 14 项检查覆盖双电话簿重名、命令选项式名称、受限账户清单读取失败、错误绑定、未连接拦截、检测跳过、仅观察不接管、既有会话退出管理、多网卡与四语显示。

以下为仍需在隔离 Windows 机器验证的项目。没有用户或企业授权的网络不得用于验证。

| 试验 | 通过条件 |
| --- | --- |
| 系统已配置 VPN | 覆盖实际拟支持的协议和认证方式，核对当前与全局条目、可见隧道类型、连接、断开及恢复。验证前不标记为已支持该协议的所有部署。 |
| 企业客户端与外部隧道 | 用厂商明确允许的账号和测试端点，按客户端与版本核对专用 IPv4 网卡、断线后重建、重新绑定、目标出口及恢复。 |
| 多网卡与受限系统 | 当前与全局同名、枚举受限、硬件信息缺失、多块活跃以太网卡均不得猜选。检查错误建议和手动补救入口。 |
| 退出控制 | 从受管理的外部客户端改为仅观察并保存。核对会话恢复与原始快照恢复均不触发旧程序。仍处于全局隧道时提示人工处理。 |

真实覆盖率需要明确定义用户样本、客户端和版本、协议组合、账户策略、成功标准及失败次数。自动化用例通过比例不能替代真实用户的切换成功率。

## 候选安装包

在 Windows 11 x64 上准备 PowerShell 7、.NET 10 SDK、Rust stable（x86_64-pc-windows-msvc）、Visual Studio C++ 构建工具、Windows SDK 与 Inno Setup 6，使用管理员终端。

```powershell
./packaging/windows/build.ps1
```

默认执行模拟回归、回环服务、原生窗口与二次启动检查。保留旧版 -SkipLiveTests 参数。输出目录为 output/windows。仅在无业务连接、无既有安装及配置的隔离 Windows 机器上运行以下命令，额外执行系统代理写入恢复、临时主机路由、恢复任务和安装卸载检查。

```powershell
./packaging/windows/build.ps1 -LiveTests
```

检测到既有安装或当前账号数据时跳过真实系统测试。逻辑检查使用 [共用探测样例](../../shared/fixtures/probes.json)，并在模拟网络上运行。完整安装验证需要在独立 Windows 测试机执行。构建报告 build-verification.json 记录实际执行范围，运行时结果见 windows-tests.json。人工核对 windows-window.png 和 100%、150%、200% 缩放下各分页、键盘操作、托盘及恢复窗口。

## 签名候选包

使用已配置 Windows 代码签名证书的独立构建机。要求 signtool.exe 位于 PATH，当前账号证书存储可使用相应私钥。通过环境变量提供证书指纹和签发机构提供的 HTTPS RFC 3161 时间戳地址。无需在仓库保存证书或私钥。

```powershell
./packaging/windows/build.ps1 -LiveTests -SignedRelease -CertificateThumbprint $env:LUOSHU_SIGNING_THUMBPRINT -TimestampServer $env:LUOSHU_TIMESTAMP_SERVER
```

该模式要求真实系统检查可执行，并核验启动器、托管程序、自有 DLL（包括主程序及恢复目录的 `luoshift_core.dll`）、安装包及安装后的恢复入口和卸载程序的签名、指纹和时间戳。构建或核验失败时不要分发目录中的文件。请复核 SHA256SUMS.txt、第三方许可、升级时旧配置保留、目标客户的 VPN 认证与断连恢复、睡眠唤醒和真实网络共存结果。签名和自动测试均不能代替这些实机检查。
