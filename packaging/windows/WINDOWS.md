# 竹鸟 Zbird 2.6.0 · Windows x64

适用于 Windows 10/11 x64。安装包未签名，请从项目正式发布页下载，核对同页 Windows 专用 SHA-256 校验文件。按当前用户安装，无需管理员权限，无需另装 Python、Node.js 或在线安装依赖。

1. 安装前从托盘退出已运行的本版。双击安装程序，阅读许可并完成安装。从桌面或开始菜单打开「竹鸟 2.6」。
2. 打开设置，填写自己的模型接口、模型名和必要密钥。未配置时模型离线是正常情况。配置后，模型体检、对话和启用的后台活动都可能产生费用。
3. 关闭主窗口会收进托盘；需要结束后端时选择「退出竹鸟」。桌面程序管理自己的本地服务，端口自动分配，不使用旧版 7712 启动脚本。不接管其他部署的服务。
4. 程序目录为 `%LOCALAPPDATA%\Programs\Zbird-2.6`。独立用户目录为 `%APPDATA%\Zbird\2.6`，含 config、data、logs、workspace。请妥善保护该目录，配置中可能含密钥。卸载前退出软件，使用 Windows「已安装的应用」卸载，用户目录保留。不会导入、覆盖或清理旧版数据。

QQ 默认关闭。需自行提供兼容网关并配置，改动后退出再启动。安装包不附带 QQ、网关、模型、语音和生图服务、视频转写环境，亦不代管网关或设置登录自启。对外发送及可选工具需另行配置验证。文件工具默认只读，不代表系统级沙箱；请仅使用可信的服务和输入。

## 随附许可

竹鸟自有代码适用 LICENSE 中的 MITNC-1.0，不是标准 MIT。仓库的 THIRD_PARTY_NOTICES.md 说明源码发行范围；本 Windows 包额外包含以下运行时，第三方组件保留各自许可：

- Electron 44.7.2：`desktop/LICENSE.electron.txt` 与 `desktop/LICENSES.chromium.html`。
- CPython 3.13.17 Windows embeddable AMD64：`python/LICENSE.txt`。仅调整 python313._pth，添加依赖和应用目录。
- Python 依赖和版本见 requirements.txt，分发许可保留在 `python/packages` 各目录下。
- 受审阅的源码版本为 v2.6.0，Windows 适配层另见仓库 packaging/windows。安装文件清单为 manifest.sha256。
