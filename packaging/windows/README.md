# Windows x64 安装包构建与验收

[安装与使用](WINDOWS.md) · [2.6.0 正式发布页](https://github.com/wenxuanlan/Zbird/releases/tag/v2.6.0)

Windows 安装包是 v2.6.0 源码发布后的补充附件。**从包含本目录的 main 提交构建，不改动原 v2.6.0 标签。** 不运行仓库根的旧启动脚本。安装使用普通用户身份，程序目录与数据目录分离，免配置 Python 环境。

## 输入

- 在 Windows x64 使用独立的、普通完整性级别的构建和验收目录。工具：Git、Python 3.13 x64、Node.js 24、pnpm 11.7、NSIS 3 Unicode（本次为 3.04）。安装包未做 Authenticode 签名。
- 从 [python.org](https://www.python.org/downloads/release/python-31317/) 取得 `python-3.13.17-embed-amd64.zip`，保存为 `cache/python.zip`。从 [Electron 44.7.2](https://github.com/electron/electron/releases/tag/v44.7.2) 取得 `electron-v44.7.2-win32-x64.zip`，保存为 `cache/electron.zip`。脚本锁定两者的 SHA-256。
- 在安装了 pip 的构建用 Python 3.13 中下载 requirements.txt 对应的 23 个官方 wheel 到 `cache/wheels/`。只使用锁定哈希的发行文件，不复制本机 Python、虚拟环境或 npm 安装目录。脚本只支持当前不含 .data 分发目录的 wheel 集合。
- 后端、内置插件、应用图标、许可证等按明确路径从标签归档读取。Web 从同一标签在空目录离线构建或按锁文件进行首次依赖准备，按文件验证产物的 SHA-256。变化时须重新审查，不能自动接受新摘要。

## 构建

在仓库根目录执行，先创建独立工作目录并准备上述两个 ZIP。以下命令假定外部工作目录名为 `ZbirdBuild`，且 build 和 ui 目录此前不存在。每一步成功才继续。

```powershell
$d = Join-Path $env:TEMP ZbirdBuild
$w = Join-Path $d 'ui/development/app/web'
python -I -m pip download --require-hashes --only-binary=:all: --no-deps -r packaging/windows/requirements.txt -d "$d/cache/wheels"
git archive --format=zip -o "$d/ui.zip" v2.6.0 development/app/web
python -I -B -m zipfile -e "$d/ui.zip" "$d/ui"
Push-Location $w
pnpm install --frozen-lockfile --ignore-scripts
pnpm run check
pnpm run build
Pop-Location
node --check packaging/windows/main.cjs
node --check packaging/windows/preload.cjs
python -I -B -X utf8 packaging/windows/assemble.py "$d/cache" "$w/dist" "$d/build"
makensis /INPUTCHARSET UTF8 "$d/build/setup.nsi"
pwsh -NoProfile -File packaging/windows/verify.ps1 -Build "$d/build"
Get-FileHash "$d/build/Zbird-2.6.0-Windows-x64-Setup.exe" -Algorithm SHA256
```

## 验收边界

- `verify.ps1` 在独立 TEMP 目录调用安装包的 `/S /VERIFYONLY` 分支，使用相同安装载荷，不登记正式安装、不写用户快捷方式。逐文件比对后，隐藏启动真实 Electron 和内置服务，检查新库、界面、插件数量、默认设置、私密对话小窗、拒绝未授权请求和正常退出，调用卸载程序并核对测试数据库保留。临时验收目录路径会输出供检查。
- 不禁用 Chromium 沙箱。若在继承低完整性标签的开发目录下运行，可能无法创建 Chromium 用户配置，须使用独立的正常 Windows 安装目录验收，不要修改系统或工作目录权限。
- 自检不覆盖交互安装向导、桌面快捷方式、已有部署迁移、真实模型、真实网关和设备。用户数据目录独立，安装包不包含外部服务的启停脚本，Windows 版不支持从「开关」页整体接管这些进程。
- 发布使用单独的 `Zbird-2.6.0-Windows-x64-Setup.exe.sha256`，旧的 `SHA256SUMS` 仅校验原源码 ZIP。不要用重建安装程序的哈希代替实际发布附件的哈希。
