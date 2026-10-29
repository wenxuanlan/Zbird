# 正式 QQ 网关启动入口：只起 SnowLuma 管理端（5099）。不登录、不加载小号、不注入 hook、不接管旧网关。
# 成功返回 = 5099 返回 200 且端口 owner 精确为本目录内置 node.exe + 绝对 index.mjs；这只代表「管理端在听」，
# 不代表小号已登录、也不代表 3000/3001 已就绪。
# 失败统一 throw：直接 -File 运行时外层 powershell 退出码非 0（cmd 不会误开网页）；
# 被 zhuniao-start.ps1 调用时由父脚本 try/catch 显示为 Bad，不会终止整个启动流程。
$ErrorActionPreference = 'Stop'

$ROOT = Split-Path -Parent $PSScriptRoot
$env:ZB_ROOT = $ROOT
. (Join-Path $PSScriptRoot 'runtime-python.ps1')
$SL = Join-Path $ROOT 'tools\snowluma-v2.1.1'
$NODE = Join-Path $SL 'node.exe'
$ENTRY = Join-Path $SL 'index.mjs'
$RT = Join-Path $SL 'config\runtime.json'
$ACCOUNTS = Join-Path $SL 'config'
# 仅使用本发行根 ROOT\.venv（选择规则见 runtime-python.ps1）
$PY = Get-RuntimePython $ROOT
$INTEGRITY_MOD = Join-Path $ROOT 'app\zhuniao2\zhuniao\windows_integrity.py'
$LogDir = Join-Path $ROOT 'logs'
$OutLog = Join-Path $LogDir 'snowluma.out.log'
$ErrLog = Join-Path $LogDir 'snowluma.err.log'

function PortUp($p, $timeoutMs = 800) {
  try {
    $c = New-Object System.Net.Sockets.TcpClient
    $t = $c.BeginConnect('127.0.0.1', $p, $null, $null)
    $ok = $t.AsyncWaitHandle.WaitOne($timeoutMs)
    if ($ok) { try { $c.EndConnect($t) } catch { $ok = $false } }
    $c.Close(); return [bool]$ok
  } catch { return $false }
}

function Fail([string]$category) { throw ('CONFLICT:' + $category) }

# 上游 types.ts 的 NetworkBase.enabled?: boolean 是可选字段、缺省即 true（adapter 同口径）。
# 所以：属性不存在 = 启用；写了就必须是真 bool true；false/null/'true' 这类一律不算启用。
function IsEnabled($net) {
  if ($null -eq $net) { return $false }
  if (-not ($net.PSObject.Properties.Name -contains 'enabled')) { return $true }
  $v = $net.enabled
  return ($v -is [bool]) -and ($v -eq $true)
}

# 严格 owner：映像路径必须精确为本目录内置 node.exe，命令行＝首参该 node、第二参绝对 index.mjs、无其余参数。
# 正反斜杠视为同一路径；只回布尔，绝不打印命令行。
function Test-OwnerIsOurs([int]$procId) {
  $cim = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $procId) -ErrorAction SilentlyContinue
  if (-not $cim) { return $false }
  if (-not $cim.ExecutablePath -or $cim.ExecutablePath -ine $NODE) { return $false }
  $cmd = [string]$cim.CommandLine
  if (-not $cmd) { return $false }
  $norm = ($cmd -replace '/', '\').Trim()
  $pat = '^\s*"?{0}"?\s+"?{1}"?\s*$' -f [regex]::Escape($NODE), [regex]::Escape($ENTRY)
  return ($norm -match $pat)
}

function Get-ListenerPids([int]$port) {
  return @(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
    Select-Object -ExpandProperty OwningProcess -Unique)
}

# 当前解释器自身令牌的完整性 RID：只跑选定的本项目 python 读它自己的令牌，不改权限、不枚举全机。
# 注意：它测的是这个子进程解释器自身的令牌（从父链继承），不是父进程令牌——不据此宣称父进程已达标。
# stdout 必须 Trim 后是纯整数且退出码为 0；其它一律当「未知」，绝不从异常输出里挑数字。
function Get-IntegrityRid {
  if (-not (Test-Path -LiteralPath $PY)) { return $null }
  if (-not (Test-Path -LiteralPath $INTEGRITY_MOD)) { return $null }
  $raw = $null
  try {
    $raw = & $PY $INTEGRITY_MOD 2>$null
    $code = $LASTEXITCODE
  } catch { return $null }
  if ($code -ne 0) { return $null }
  $text = ([string]($raw | Out-String)).Trim()
  if ($text -notmatch '^\d+$') { return $null }
  return [int]$text
}

# ── 已经在跑？只认「本目录严格 owner + HTTP 200」，其它一律当冲突，不接管 ──────
if (PortUp 5099) {
  $owners = Get-ListenerPids 5099
  if ($owners.Count -eq 0) { Fail 'port_5099_owner_unknown' }
  foreach ($o in $owners) { if (-not (Test-OwnerIsOurs ([int]$o))) { Fail 'port_5099_owner_not_ours' } }
  try {
    $r = Invoke-WebRequest -Uri 'http://127.0.0.1:5099/' -UseBasicParsing -TimeoutSec 5
    if ([int]$r.StatusCode -ne 200) { Fail 'webui_not_healthy' }
  } catch { Fail 'webui_not_healthy' }
  Write-Output 'ALREADY_RUNNING'
  Write-Output ('OWNER_PIDS=' + ($owners -join ','))
  Write-Output 'NOTE=管理端已在运行；这只说明管理端在听，不代表小号已登录、也不核其令牌完整性。'
  return
}

# ── 前置：配置/冲突必须精确通过，否则不启动 ─────────────────
# 真正 spawn 的那一步单独成函数：离线检查整替它来数次数，不必复制整份脚本。
function Start-GatewayProcess {
  if (-not (Test-Path -LiteralPath $LogDir)) { [void](New-Item -ItemType Directory -Path $LogDir -Force) }
  $sp = New-Object System.Diagnostics.ProcessStartInfo
  $sp.FileName = $env:ComSpec
  $sp.Arguments = '/d /c ""{0}" "{1}" 1>> "{2}" 2>> "{3}""' -f $NODE, $ENTRY, $OutLog, $ErrLog
  $sp.WorkingDirectory = $SL
  $sp.UseShellExecute = $false
  $sp.CreateNoWindow = $true
  $sp.EnvironmentVariables['SNOWLUMA_HOOK_AUTOLOAD'] = '0'
  $sp.EnvironmentVariables['SNOWLUMA_HOOK_AUTOLOAD_ALL'] = '0'
  try { return [System.Diagnostics.Process]::Start($sp) } catch { Fail 'spawn_failed' }
}

if (-not (Test-Path -LiteralPath $NODE)) { Fail 'builtin_node_missing' }
if (-not (Test-Path -LiteralPath $ENTRY)) { Fail 'entry_missing' }
if (-not (Test-Path -LiteralPath $RT)) { Fail 'runtime_config_missing' }

try { $rt = Get-Content -LiteralPath $RT -Raw -Encoding UTF8 | ConvertFrom-Json } catch { Fail 'runtime_config_unreadable' }
if ($rt.webuiPort -ne 5099) { Fail 'webui_port_not_5099' }
if ($rt.webuiHost -ne '127.0.0.1') { Fail 'webui_host_not_loopback' }
if (-not ($rt.hookAutoLoad -is [bool]) -or $rt.hookAutoLoad -ne $false) { Fail 'hook_autoload_not_false' }

$accs = @(Get-ChildItem -LiteralPath $ACCOUNTS -Filter 'onebot_*.json' -File -ErrorAction SilentlyContinue)
if ($accs.Count -eq 0) { Fail 'account_config_missing' }
$accOk = 0
foreach ($a in $accs) {
  try { $j = Get-Content -LiteralPath $a.FullName -Raw -Encoding UTF8 | ConvertFrom-Json } catch { continue }
  $http = @($j.networks.httpServers | Where-Object { $_ })
  $ws = @($j.networks.wsServers | Where-Object { $_ })
  $h = $http | Where-Object { $_.host -eq '127.0.0.1' -and [int]$_.port -eq 3000 -and (IsEnabled $_) }
  $w = $ws | Where-Object { $_.host -eq '127.0.0.1' -and [int]$_.port -eq 3001 -and (IsEnabled $_) }
  if (@($h).Count -ge 1 -and @($w).Count -ge 1) { $accOk++ }
}
if ($accOk -ne $accs.Count) { Fail 'account_onebot_not_loopback_or_ports' }

$old = @(Get-CimInstance Win32_Process -Filter "Name='LuckyLillia.exe' OR Name='pmhq-win-x64.exe' OR Name='node.exe'" -ErrorAction SilentlyContinue |
  Where-Object { $_.CommandLine -and $_.CommandLine -match 'llbot\.js|LuckyLillia|pmhq' })
if ($old.Count -gt 0) { Fail 'old_gateway_running' }

foreach ($p in 3000, 3001) { if (PortUp $p) { Fail ('port_already_listening_' + $p) } }

# ── 完整性门（必须在 spawn 之前；低/未知都不启动，也不去碰任何已存在实例）──────
$rid = Get-IntegrityRid
if ($null -eq $rid) {
  throw 'INTEGRITY:unknown|读不到当前进程的完整性级别，按未知处理、不启动。请关闭以受限令牌启动的竹鸟/代理父链，然后在正常桌面用资源管理器双击 scripts\启动QQ网关.cmd（不需要管理员）。'
}
if ($rid -lt 8192) {
  throw ('INTEGRITY:low|当前令牌完整性偏低（RID=' + $rid + '），低令牌会沿启动链继承，改 ACL 或强制管理员都不根治。请关闭以受限令牌启动的竹鸟/代理父链，然后在正常桌面用资源管理器双击 scripts\启动QQ网关.cmd（不需要管理员）。')
}

# ── 启动（固定 CWD + 显式关掉 Windows 上真正生效的自动挂载闸）──
# 独立入口不依赖全量启动脚本，logs 目录自己保证存在。
if (-not (Test-Path -LiteralPath $LogDir)) { [void](New-Item -ItemType Directory -Path $LogDir -Force) }

$proc = Start-GatewayProcess
Write-Output ('SPAWNED cmd_pid=' + $proc.Id)

$up = $false
for ($i = 0; $i -lt 60; $i++) { Start-Sleep -Seconds 1; if (PortUp 5099) { $up = $true; break } }
if (-not $up) { Fail 'webui_port_not_listening' }

try {
  $r = Invoke-WebRequest -Uri 'http://127.0.0.1:5099/' -UseBasicParsing -TimeoutSec 10
  Write-Output ('HTTP_ROOT_STATUS=' + [int]$r.StatusCode)
  if ([int]$r.StatusCode -ne 200) { Fail 'http_root_not_200' }
} catch { Fail 'http_root_unreachable' }

$owners = Get-ListenerPids 5099
if ($owners.Count -eq 0) { Fail 'port_5099_owner_unknown' }
foreach ($o in $owners) { if (-not (Test-OwnerIsOurs ([int]$o))) { Fail 'port_5099_owner_not_ours' } }
Write-Output ('OWNER_PIDS=' + ($owners -join ','))
Write-Output ('LOG_OUT=' + $OutLog)
Write-Output ('LOG_ERR=' + $ErrLog)
Write-Output 'READY_MANAGEMENT_ONLY'
Write-Output 'NOTE=管理端已在听（http://127.0.0.1:5099）；首次初始密码见本机 logs\snowluma.out.log，勿外传。3000/3001 与小号登录需在管理端手动加载后才算数。'
