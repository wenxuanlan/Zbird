# Zbird

> **[竹鸟 2.7.3 · Windows x64 安装包与源码](https://github.com/wenxuanlan/Zbird/releases/tag/v2.7.3)** · [发布说明](development/RELEASE-2.7.3.md) · [使用说明](development/docs/想法与关注-技能与作品使用说明.md)
>
> 源码请选择 `Zbird-2.7.3-source.zip`，用 `SHA256SUMS` 校验。本版统一 QQ 与桌面私密对话的未读查阅，改进向量补建与每日整理。
>
> Windows 10/11 x64 请选择 `Zbird-2.7.3-Windows-x64-Setup.exe`，用同名 `.sha256` 校验。[安装说明](packaging/windows/WINDOWS.md)。按当前用户安装，程序未签名，内置 Python，不包含模型和 QQ 网关。升级前退出并备份 2.7 用户目录。
>
> **升级前检查向量设置。** 启用后，历史私人内容和查询可能发送至所配向量服务并计费。不希望外发，请先在旧版关闭向量记忆。
>
> [历史 2.7.2](https://github.com/wenxuanlan/Zbird/releases/tag/v2.7.2) · **[历史 2.6.0 · Windows x64 安装包与源码](https://github.com/wenxuanlan/Zbird/releases/tag/v2.6.0)** · [历史版本 2.5.0](https://github.com/wenxuanlan/Zbird/releases/tag/v2.5.0)
>
> [源码和离线验证](development/README.md) · [桌面适配与安装包构建](packaging/windows/README.md) · [工具审查](development/docs/竹鸟2.6工具审查.md)。下文和根目录脚本只适用于历史 2.1 工程，请勿混装。

[2.7 开发日志](development/docs/竹鸟2.7开发日志.md)记录验证范围与仍待观察的问题。正式发行不代表已完成长期稳定性验收。

## 历史版本 2.1

竹鸟 2.1.0 · Windows x64 独立目录发行源代码。

## 源码更新（2026-12-07）

本次更新是公开源码进度，并非新的二进制发行或版本标签。更新包括模型服务商与模型目录管理、QQ 消息展示和动作回执、主会话调度、日常学习及工具改进。

公开版仍保留明确的工作权限档位，首次运行默认只读；QQ 仍默认关闭，工作区默认位于本安装的 `workspace/`。未采用本机分支的默认全权限或取消已有身份校验的设置。文件权限档位不是宿主命令的操作系统沙箱；不要将宿主命令权限授予不信任的输入来源。

## 隐私与许可

本公开副本不包含原使用者的记忆、聊天记录、竹鸟人格正文、个人规则、账户配置、令牌、签名凭据、本地 Python 环境或模型。首次运行生成本目录自己的配置与数据，请勿把运行后的 `data/`、`config/`、`logs/`、`.venv/` 再上传。

竹鸟自有代码、文档及相关文件采用 [MIT + NO CLAUDE License（MITNC-1.0）](LICENSE)，标识为 `LicenseRef-MITNC-1.0`。这是**源码可用许可**，不是标准 MIT，也不符合 OSI 的开源定义。除协议指定的排除方外，允许使用、修改、再分发和商用。复制或分发时须保留许可所要求的声明；再分发、再许可及衍生作品仍须遵守第 2 节对 Anthropic 等排除方的限制。独立用户选择工具的规则见第 2(c) 节。完整条款以本仓库的 [LICENSE](LICENSE) 为准，文本来自 [the-shop/mitnc](https://github.com/the-shop/mitnc/blob/c60939f0d38bcd3368c16680de33d2cf96adb87a/LICENSE)。

第三方组件仍适用其各自的许可证，见 [第三方声明](THIRD_PARTY_NOTICES.md)。发行包应保留本项目许可及 Electron 与 Chromium 等第三方许可文件。QQ 网关、GPT-SoVITS、模型与其他外部软件不随包提供，应自行取得合法副本并遵守上游使用条件。

## Windows x64 ZIP 布局

```text
发行根/
  LICENSE                  # 竹鸟自有部分的 MITNC-1.0 许可
  THIRD_PARTY_NOTICES.md   # 第三方组件另遵循原许可
  desktop/                 # 完整 Electron 目录，不是单个 exe
  app/zhuniao2/            # 后端代码与依赖声明
  app/web/dist/            # 净源码构建的前端
  plugins/                 # 经审查的内置插件源码
  scripts/                 # 本目录启动、停止与实例归属检查
  初始化环境.ps1
```

此源码目录不承诺已含构建产物。桌面 ZIP 需另行构建和验收，不能将仅含外壳的 exe 当作完整应用。ZIP 为未签名发行，Windows 可能显示未知发布者警告；请核对来源和公布的文件哈希，不必关闭系统安全功能。

## 初始化与启动

1. 将完整 ZIP 解压到本人可写的普通本地目录（支持空格和中文），不要放入系统受保护目录或覆盖其他安装。
2. 安装 **系统 Python 3.12 x64**（含 `venv` 和 `pip`），保留该系统安装。环境脚本不会安装 Python，也不会复制他人的虚拟环境。
3. 在 PowerShell 运行，显式给出刚安装的系统解释器路径：

   ```powershell
   & '.\初始化环境.ps1' -Python312 'C:\Python312\python.exe'
   ```

   此示例路径需按实际安装修改。脚本核验版本、64 位及非虚拟环境后，仅创建本目录 `.venv`，再执行其 `python -m pip install -e app/zhuniao2`。安装依赖需要网络；脚本不启动业务。已有 `.venv` 时拒绝覆盖；失败时保留现场，由用户检查后处理。
4. 初始化成功后双击 `desktop` 内的竹鸟程序。必须保留同级 `app`、`scripts`、`plugins` 与完整桌面资源。默认端口为 `127.0.0.1:7712`；不能同时运行多个占用该端口的安装。
5. 首次配置由本人填写模型接口、账号和使用范围。公开副本默认 `qq_enabled=false`，需要本人明确配置后才开启 QQ 直连。关闭窗口可能收进托盘；“退出软件”会按本目录实例凭据停止本体，不按进程名强杀。

虚拟环境依赖创建它的系统 Python。移动发行目录后应在新位置重新建立环境，不要从原机器复制 `.venv`。本体不会自动使用其他安装的外置 Python、配置或管理令牌。

## 可选组件

- QQ 网关：用户自行在 `tools/snowluma-v2.1.1/` 安装对应程序与自己的配置。保留原一键启动语义：点击“一键启动（全部）”会请求启动 QQ 网关；未安装会明确报缺组件。仅打开面板不安装网关。配置 QQ 后的运行可能收发消息，请自行确认授权对象。
- 语音：用户自行在 `tools/GPT-SoVITS-v2pro/` 安装其 `runtime/python.exe`、`api_v2.py`、`GPT_SoVITS/configs/tts_infer.yaml` 及合法模型。语音不随一键启动，但随一键关闭；只识别同发行根的固定程序与参数，不接管其他安装。
- ComfyUI：可选生图后端，不随公开源码或发行包提供。进程管理只认本安装 `tools/ComfyUI/` 内的固定入口与配置的本地端口，并不接管任意外部进程。源码更新未验证真实 ComfyUI 安装或生成请求。
- 视频转写：可自行安装后端的 `video` extra，并提供 `ffmpeg`、`ffprobe` 与 CTranslate2 Whisper 模型。模型不随包提供。
- 旧模型代理已退役，不会随桌面启动；历史兼容入口如需人工使用，其 Node 解释器只认 `tools/nodejs/node.exe`，不查原机器固定盘符。

## 从源码构建

前端使用 Node.js 与 pnpm；依赖按 `app/web/pnpm-lock.yaml` 安装。后端依赖以 `app/zhuniao2/pyproject.toml` 为准，包括 Windows 所需时区数据与 WebSocket 客户端。

```powershell
# 在 app/web 中，由操作者明确执行：
pnpm install --frozen-lockfile
pnpm build
pnpm desktop:dir
```

`desktop:dir` 仅构建未签名 Windows x64 目录，不发布 GitHub Release，不读取签名凭据。将完整 `release/win-unpacked` 内容放入 ZIP 的 `desktop/`，并附净后端、前端 `dist`、插件、脚本与此说明。不要复制开发机的整个项目根、缓存、配置、日志或旧打包目录。

## 验证边界

桌面入口在加载主页面、重载与私聊页面前使用本发行目录令牌验证服务；命令行一键启动脚本的端口探测仅表示端口在监听，不证明服务属于本发行。不要在其他安装占用 7712 时运行一键启动脚本；它不能替代桌面的归属验证。

静态语法、离线 mock 测试、构建成功、实际桌面运行和真实收发是不同验收阶段。启动后端会初始化调度器与插件，不是无业务测试；未经明确授权不要为验收启动应用或外部服务。此说明不代表已经完成净机运行或真实外发验收。
