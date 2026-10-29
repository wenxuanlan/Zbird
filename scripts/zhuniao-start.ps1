# 竹鸟 2.0 · 一键启动
# ─────────────────────────────────────────────────────────────
# 拉开的东西（缺哪个补哪个，已经在跑的不动）：
#   ① QQ 网关       5099/3000/3001   小号 QQ 的网关（SnowLuma，固定 tools\snowluma-v2.1.1）——默认不启动；不会关闭已有网关或阻断外发，需启动加 -WithQQ
#   ② 竹鸟服务      127.0.0.1:7712   大脑：记忆、人格、工具、任务、界面后端——默认拉
#   ③ 竹鸟署理      ——               v2 里署理就在服务里（界面「开关」页 /tick），不再单独拉进程
#
# 已退役：模型代理 127.0.0.1:8890 与帮手接线员 tools\dsh-relay.mjs。
#   这里不再拉起、不再判活、也不再算进「起没起好」。模型直连改在设置页填上游地址；
#   旧参数 -WithRelay / -SkipRelay 只留着不报参数错，写了也不启旧服务。
#
# 用法：双击 scripts\启动竹鸟.cmd，或 powershell -File scripts\zhuniao-start.ps1
# 参数：-WithQQ（营业：拉 SnowLuma 网关）/ -SkipQQ / -SkipWorker / -NoBrowser

param(
  [switch]$SkipQQ,
  [switch]$SkipWorker,
  [switch]$SkipRelay,   # 已退役：只兼容旧命令行，不启帮手接线员
  [switch]$WithQQ,
  [switch]$WithRelay,   # 已退役：只兼容旧命令行，不启帮手接线员
  [switch]$NoBrowser,   # 旧参数名，留着兼容；主线是默认不开浏览器
  [switch]$WithEars,
  [switch]$Browser,     # 明确要自动开界面才加这个
  [switch]$只看
)

if ($只看) {
  Write-Output '静态启动计划（不读配置、不探活，不代表实际运行状态）'
  Write-Output '竹鸟服务 127.0.0.1:7712：未监听时补起'
  if ($SkipQQ -or -not $WithQQ) { Write-Output 'QQ 网关 5099/3000/3001：跳过启动，不关闭已有网关、不禁止外发' }
  else { Write-Output 'QQ 网关 5099/3000/3001：固定 tools\snowluma-v2.1.1 为工作目录、用其中内置 node 起 index.mjs，并设 SNOWLUMA_HOOK_AUTOLOAD=0 与 SNOWLUMA_HOOK_AUTOLOAD_ALL=0（后者仅 linux 生效）；要求 config\runtime.json 的 hookAutoLoad=false 且存在 onebot_<小号UIN>.json；旧 LuckyLillia/pmhq/llbot.js 仍在跑或 3000/3001 被别的进程占着则拒绝启动；5099 只代表管理端' }
  Write-Output '模型代理 127.0.0.1:8890：已退役，不启动'
  Write-Output '帮手接线员：已退役，不启动（-WithRelay/-SkipRelay 只兼容，不启旧服务）'
  Write-Output '署理：服务内运行；SkipWorker 为兼容参数，不跳过服务。耳朵 9222：仅状态检查，从不启动'
  if ($WithEars) { Write-Output 'WithEars：9222 未通时给出手动启动提示' }
  if ($Browser) { Write-Output 'Browser：7712 可连接时打开界面；NoBrowser 为兼容参数，不覆盖 Browser' }
  return
}

$ErrorActionPreference = "Continue"
$ROOT = Split-Path -Parent $PSScriptRoot
$env:ZB_ROOT = $ROOT
. (Join-Path $PSScriptRoot 'runtime-python.ps1')

# —— python 的两个编码变量：控制台默认 GBK，中文日志会炸 ——
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'

# 仅使用本发行根 ROOT\.venv（选择规则见 runtime-python.ps1）
$PY = Get-RuntimePython $ROOT
$SL_ROOT = Join-Path $ROOT "tools\snowluma-v2.1.1"
$SL_NODE = Join-Path $SL_ROOT "node.exe"
$SL_ENTRY = Join-Path $SL_ROOT "index.mjs"
$LogDir = Join-Path $ROOT "logs"
$LogFile = Join-Path $LogDir "启动竹鸟.log"
$RunDir = Join-Path $ROOT "data\run"
New-Item -ItemType Directory -Force -Path $LogDir, $RunDir | Out-Null

function Say($text, $color = 'Gray') {
  Write-Host $text -ForegroundColor $color
  try {
    $stamp = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    Add-Content -Path $LogFile -Value ($stamp + '  ' + $text) -Encoding utf8
  } catch {}
}

function PortUp($p, $timeoutMs = 800) {
  try {
    $c = New-Object System.Net.Sockets.TcpClient
    $t = $c.BeginConnect('127.0.0.1', $p, $null, $null)
    $ok = $t.AsyncWaitHandle.WaitOne($timeoutMs)
    if ($ok) { try { $c.EndConnect($t) } catch { $ok = $false } }
    $c.Close()
    return [bool]$ok
  } catch { return $false }
}

function WaitPort($p, $seconds = 40) {
  for ($i = 0; $i -lt $seconds; $i++) { Start-Sleep -Seconds 1; if (PortUp $p) { return $true } }
  return $false
}

function NodeAlive($pattern) {
  return @(Get-CimInstance Win32_Process -Filter "Name='node.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match $pattern }).Count -gt 0
}
function ServiceAlive() { return PortUp 7712 }
function NormalizeCmd([string]$cmd) {
  # 判归属只做字面比较：斜杠统一成反斜杠、去首尾空白；不做模糊匹配。
  if (-not $cmd) { return '' }
  return (($cmd -replace '/', '\').Trim())
}

function SnowLumaArgv() {
  # 本目录 SnowLuma 的两种合法命令行写法（带引号 / 不带引号），没有额外参数才算。
  return @(('"{0}" "{1}"' -f $SL_NODE, $SL_ENTRY), ('{0} {1}' -f $SL_NODE, $SL_ENTRY))
}

function SnowLumaAlive() {
  $want = SnowLumaArgv
  return @(Get-CimInstance Win32_Process -Filter "Name='node.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $want -contains (NormalizeCmd $_.CommandLine) }).Count -gt 0
}

function PortOwnedBySnowLuma([int]$port) {
  # 端口通了不等于网关是我们的：逐个听者核命令行，任一不是本目录 SnowLuma 就不算。
  try { $ids = @(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction Stop | Select-Object -ExpandProperty OwningProcess -Unique) }
  catch { return $false }
  if (-not $ids.Count) { return $false }
  $want = SnowLumaArgv
  foreach ($procId in $ids) {
    try { $c = NormalizeCmd (Get-CimInstance Win32_Process -Filter ("ProcessId=" + [int]$procId) -ErrorAction Stop).CommandLine }
    catch { return $false }
    if (-not ($want -contains $c)) { return $false }
  }
  return $true
}

function OldGatewayAlive() {
  # 旧网关（LuckyLillia 桌面 / pmhq / llbot.js）在跑就是冲突；不自动关它。
  if (@(Get-CimInstance Win32_Process -Filter "Name='LuckyLillia.exe' OR Name='pmhq-win-x64.exe'" -ErrorAction SilentlyContinue).Count -gt 0) { return $true }
  return (NodeAlive 'llbot\.js')
}

function Step($n, $name) { Write-Host ("[" + $n + "/3] " + $name) -NoNewline -ForegroundColor White }
function Ok() { Say " 好了 ✓" 'Green' }
function Bad($what, $why) { Say (" ★ " + $why) 'Red'; $script:bad += $what }

$bad = @()
Write-Host ""
Say "═══════════ 竹鸟 2.0 · 一键启动 ═══════════" 'Cyan'
Write-Host ""

# ── ① QQ 网关（SnowLuma）────────────────────────────────────
Step 1 "QQ 网关（SnowLuma：管理端 5099 / 接口 3000 / 通道 3001）"
if ($SkipQQ) { Say "   按 -SkipQQ 跳过 ·" 'DarkGray' }
elseif (-not $WithQQ) { Say "   未请求启动 QQ 网关；不会关闭已运行的网关或禁止外发。需启动网关加 -WithQQ ·" 'DarkGray' }
else {
  # 启动逻辑只在 scripts\start-gateway.ps1（桌面 cmd 与这里共用同一入口），此处只转发与显示。
  $gatewayScript = Join-Path $PSScriptRoot 'start-gateway.ps1'
  if (-not (Test-Path -LiteralPath $gatewayScript)) {
    Bad "QQ 网关（没装）" "找不到 scripts\start-gateway.ps1"
  } else {
    Say "   正在拉起（固定工作目录 tools\snowluma-v2.1.1、内置 node；低令牌会被拒）…" 'Gray'
    try {
      $gwOut = & $gatewayScript 2>&1
      $gwText = [string]($gwOut | Out-String)
      if ($gwText -match 'ALREADY_RUNNING') {
        Ok
        Say "   本目录的 SnowLuma 管理端已在跑 ✓（只核了本目录 owner 与 HTTP 200，不核其令牌）" 'Green'
      } else {
        Ok
        Say "   管理端 http://127.0.0.1:5099；首次初始密码见本机 logs\snowluma.out.log，勿外传；登录后完成协议确认、顺手改密" 'Gray'
      }
      Say "   3000/3001 与小号登录都要在管理端手动加载后才算数；现在只是管理端在听，不算已登录" 'Yellow'
    } catch {
      $why = [string]$_.Exception.Message
      if ($why -match '^INTEGRITY:(?:low|unknown)\|(.+)$') {
        Bad "QQ 网关（完整性）" $Matches[1]
      } elseif ($why -match '^CONFLICT:port_5099_owner_(?:not_ours|unknown)$') {
        Bad "QQ 网关（端口被占）" "5099 被别的进程占着，不是本目录内置 node + 绝对 index.mjs；不接管、不自动关"
      } elseif ($why -match '^CONFLICT:port_already_listening_(3000|3001)$') {
        Bad "QQ 网关（端口被占）" ("接口端口 " + $Matches[1] + " 被非本目录 SnowLuma 的进程占着；不接管、不自动关")
      } elseif ($why -match '^CONFLICT:old_gateway_running$') {
        Bad "QQ 网关（冲突）" "旧 LuckyLillia/pmhq/llbot.js 还在跑；不自动关旧，人工处理后再启动"
      } else {
        Bad "QQ 网关" ("没起来：" + $why + "（看 logs\snowluma.err.log）")
      }
    }
  }
}

# ── ② 竹鸟服务（大脑）───────────────────────────────────────
Step 2 "竹鸟服务（7712）"
if (ServiceAlive) { Say "   已经在跑 ✓" 'Green' }
else {
  Write-Host "   正在拉起…" -NoNewline
  # 从本发行的 app\zhuniao2 通过 cmd /c 启动实例入口，不使用 ShellExecute。
  $psi = New-Object System.Diagnostics.ProcessStartInfo
  $psi.FileName = "$env:ComSpec"
  # cmd /c 的外层引号对包住整条命令，内层引号留给带空格路径（cmd 经典惯用法）
  $psi.Arguments = '/c ""{0}" "{1}\scripts\service-instance.py" >> "{2}\service.out.log" 2>&1"' -f $PY, $ROOT, $LogDir
  $psi.WorkingDirectory = Join-Path $ROOT 'app\zhuniao2'
  $psi.UseShellExecute = $false
  $psi.CreateNoWindow = $true
  [void][System.Diagnostics.Process]::Start($psi)
  if (WaitPort 7712 30) { Ok } else { Bad "竹鸟服务" "没起来（看 logs\service.err.log）" }
}

# ── ③ 竹鸟署理（后台工序）───────────────────────────────────
# v2 里署理不再单独开进程：消化记忆/推任务/主动说话都在服务里（界面「开关」页可点，/api/zb/tick）。
Step 3 "竹鸟署理（后台工序）"
Say "   v2 不用单独拉——署理活在服务里（界面「开关」页管她） ·" 'DarkGray'

# ── 收尾 ────────────────────────────────────────────────────
Write-Host ""
Say "─────────────── 现在什么情况 ───────────────" 'Cyan'
$rows = @(
  @{ 名字 = "SnowLuma 管理端"; 端口 = 5099; 必须 = $false },
  @{ 名字 = "SnowLuma 接口"; 端口 = 3000; 必须 = $false },
  @{ 名字 = "SnowLuma 通道"; 端口 = 3001; 必须 = $false },
  @{ 名字 = "竹鸟服务";  端口 = 7712; 必须 = $true },
  @{ 名字 = "网易云耳朵"; 端口 = 9222; 必须 = $false }
)
foreach ($r in $rows) {
  $up = PortUp $r.端口
  $mark = if ($up) { "✓" } elseif ($r.必须) { "✗" } else { "·" }
  $color = if ($up) { "Green" } elseif ($r.必须) { "Red" } else { "DarkGray" }
  Say ("   " + $mark + "  " + $r.名字.PadRight(12) + $r.端口) $color
}
if ($WithEars -and -not (PortUp 9222)) {
  Say "   （-WithEars 开了，但网易云的调试口没起 —— 先退掉网易云再双击 tools\start-ncm-cdp.cmd）" 'DarkYellow'
}

Write-Host ""
if ($bad.Count -eq 0) {
  if ((PortUp 3000) -and (PortUp 3001)) { Say "网关端口可连接；QQ 登录、账号身份和收发仍需单独验收。" 'Green' }
  else { Say "未检测到完整网关端口；这不是禁止外发的保证。需启动网关可加 -WithQQ，收发验收前先确认账号与允许对象。" 'Green' }
  Say ("   软件界面：" + 'http://127.0.0.1:7712/') 'DarkGray'
} else {
  Say ("这几个没起来：" + ($bad -join "、")) 'Yellow'
  Say "   日志都在 logs\ 下面；界面上看 总览 / 日志 也可以。" 'DarkGray'
}

# 浏览器：默认不再自动开（后台跑起浏览器的 ShellExecute 在本机会被 0xFFFFFFFE 钩死，
# 连 catch 都救不了整段流水账没了；主人从桌面/界面进，想开加 -Browser）。
if ($Browser -and (PortUp 7712)) {
  try {
    $bpsi = New-Object System.Diagnostics.ProcessStartInfo
    $bpsi.FileName = 'http://127.0.0.1:7712/'
    $bpsi.UseShellExecute = $true
    [void][System.Diagnostics.Process]::Start($bpsi)
    Say "   已经帮你在浏览器里打开界面了。" 'DarkGray'
  } catch {
    Say "   （浏览器没打开成，自己点这个地址就行：http://127.0.0.1:7712/）" 'DarkGray'
  }
}

Write-Host ""
if ($bad.Count) { exit 1 }
