# 络枢图标生成记录

## 0.4.0 RC 5 起采用 B2 流环

根据选定稿重绘的 [FlowRing.svg](FlowRing.svg) 是彩色母版，菜单栏沿用独立的 [MenuBar.svg](MenuBar.svg)。具体使用见 [素材说明](Brand.md)。

在含 sharp 的 Node 环境和装有 iconutil 的 Mac 上，从仓库根目录运行 `node tools/network-scenes/assets/export.cjs`。脚本回读 ICNS 和 ICO 的 10 档资源，写入本目录的 AppIcon.icns、network-scenes-icon.png 和 Windows 工程的 Assets/AppIcon.ico，并汇总到 output/brand-rc6。更换图标后需重新构建应用、截图、视频和媒体包，重新签名和公证。
