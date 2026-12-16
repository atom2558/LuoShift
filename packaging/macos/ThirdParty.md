# 第三方组件

共享规则库由 Rust 编译，未引入第三方 Cargo 依赖。压缩包附带构建工具链的 Rust-COPYRIGHT-library.html 和项目 MIT 许可。

本包使用 [Astral 的 python-build-standalone 20261211](https://github.com/astral-sh/python-build-standalone/releases/tag/20261211) 分发的 CPython 3.13.18。络枢将 arm64 和 x86_64 二进制合并为通用版本，调整了运行时的架构选择，移除了包管理、图形工具及部分未使用扩展。未修改 CPython 核心源代码。

Python 许可与上游组件声明随包保存。右键点击「络枢.app」，选择「显示包内容」，打开以下目录。

- Python 许可位于 Contents/Resources/Runtime/lib/python3.13/LICENSE.txt。
- 上游发行版附带的第三方声明位于 Contents/Resources/Runtime/licenses/，其中可能包含本次裁剪后未使用的组件。

FlClash、Mihomo、VPN 客户端、Ghostty 及可配置的其他应用均由用户单独安装。
