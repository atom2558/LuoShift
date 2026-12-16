# LuoShift roadmap · 络枢路线图

[Current release](https://github.com/zcofl/LuoShift/releases/tag/v0.5.0-rc.2) · [Report a result](https://github.com/zcofl/LuoShift/issues/new/choose) · [Contribute](CONTRIBUTING.md)

The Mac release candidate includes a separate recovery app. Windows is a source preview. These priorities describe the evidence we want to gather before expanding support. Dates and platform parity remain open.

| Priority | What we want to verify | How you can help |
| --- | --- | --- |
| Recovery on Mac | Cancel before applying, preserve an existing VPN on quit, recover after an interrupted switch | Report the exact stage and outcome on Apple silicon or Intel. Mention Rosetta if used. |
| VPN and proxy compatibility | Distinguish detection, verification, connection control and cleanup for each client version | Share one observed result, including what you left untested. Successful setups are welcome. |
| Windows 11 x64 | Validate installation, upgrade, launch, permission denial, recovery and removal on a disposable PC | Review the [build guide](packaging/windows/BUILD.md) and flag missing prerequisites or unclear steps. |
| Shared rules | Keep decisions consistent while preserving platform differences | Add a synthetic boundary case to [shared fixtures](shared/fixtures) and check both adapters. |

A build passing CI covers compilation and automated tests. We still need real-device evidence for supported workflows. Never post production data or risk disconnecting a remote session to reproduce a problem.

## 如何参与

Mac 目前提供候选版及独立恢复工具，Windows 提供源码预览。我们优先核实退出与恢复行为、不同版本 VPN 和代理客户端的支持范围，以及 Windows 11 的安装与卸载流程。平台支持以实际验证为准，暂未确定发布日期。

可以用中文提交成功或失败的案例。请说明系统、处理器、软件版本、原有连接状态和实际结果，未测试的步骤请留空或标注。无需为了反馈再次切换网络。请勿公开真实地址、配置、日志、截图或凭据。
