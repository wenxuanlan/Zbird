# 竹鸟 2.0 · 关闭；无法证明归属的实例保留，不按名称强杀。
# 已退役：模型代理 8890 与帮手接线员（tools\dsh-relay.mjs）。
#   全停不再碰这两个旧引擎（本次也没有进程操作授权）；显式传 -Component proxy/relay
#   只给出退役说明，不枚举、不停止。-KeepProxy 只兼容旧命令行，不起作用。
param(
  [switch]$KeepProxy,   # 已退役：只兼容旧命令行，模型代理不再由这里停止
  [switch]$KeepLLBot,
  [switch]$只看,
  [ValidateSet('all','service','worker','relay','proxy','gateway','voice','comfy')][string]$Component = 'all',
  [ValidateRange(0,5)][int]$DelaySeconds = 0,
  # 语音工具的绑定地址由程序从插件设置传入；不给就不猜（保留并报明）。
  [string]$VoiceHost = '',
  [int]$VoicePort = 0,
  [string]$ComfyHost = '',
  [int]$ComfyPort = 0,
  [switch]$ResultJson
)

$RetiredComponent = @('proxy', 'relay')

if ($只看) {
  Write-Output '静态关闭计划（不读配置、不枚举进程、不联网，不代表实际运行状态）'
  Write-Output '竹鸟服务 7712：仅本启动器记录且 pid/creation/exe/root/入口全部复核的实例可停止；无记录旧实例与独立署理保留'
  Write-Output "范围 $Component；延迟 $DelaySeconds 秒（只看不等待）；以下为静态规则，不执行停止"
  if ($RetiredComponent -contains $Component) { Write-Output "$Component：已退役，不枚举、不停止；历史实现与凭据数据保留" }
  if ($KeepLLBot) { Write-Output 'QQ 网关 5099/3000/3001：按 KeepLLBot 保留' }
  else { Write-Output 'QQ 网关 5099/3000/3001：仅本 root\tools\snowluma-v2.1.1 内置 node + 该目录 index.mjs 且无额外参数匹配才停止；旧 LuckyLillia/pmhq/llbot.js 与 QQ.exe 一律保留' }
  Write-Output '模型代理 8890 / 帮手接线员：已退役，全停不碰；本次不做任何旧引擎进程操作'
  Write-Output '耳朵 9222：不停止；任何归属不明/路径不可得/PID 重用/停止失败均不计成功'
  Write-Output '语音工具（GPT-SoVITS）：仅固定 runtime\python.exe + 绝对 api_v2.py + 严格 -a/-p/-c 匹配才停止；地址取不到就保留报明'
  Write-Output 'ComfyUI：仅固定 venv/base Python + 绝对 main.py + 完整固定参数；127.0.0.1/localhost/::1 地址无效则保留'
  return
}

$ErrorActionPreference = 'Continue'
$ROOT = Split-Path -Parent $PSScriptRoot
. (Join-Path $PSScriptRoot 'runtime-python.ps1')
$LogFile = Join-Path $ROOT 'logs\关闭竹鸟.log'
$script:retained = 0
$script:totalStopped = 0
if ($DelaySeconds) { Start-Sleep -Seconds $DelaySeconds }

function Say($text, $color = 'Gray') {
  Write-Host $text -ForegroundColor $color
  try { Add-Content -Path $LogFile -Value ((Get-Date).ToString('yyyy-MM-dd HH:mm:ss') + '  ' + $text) -Encoding utf8 -ErrorAction Stop } catch {}
}

function KillBy($filter, $pattern, $label, $exe = '', $entry = '', $tail = '', $commandExe = $null, [switch]$allowExited) {
  $stopped = 0
  try { $procs = @(Get-CimInstance Win32_Process -Filter $filter -ErrorAction Stop | Where-Object { $_.CommandLine -match $pattern }) }
  catch { $script:retained++; Say "   $label 无法枚举，未停止：$($_.Exception.Message)" 'Yellow'; return 0 }
  if ($allowExited) { $procs = @($procs | Sort-Object CreationDate -Descending) }
  if ($null -eq $commandExe) { $commandExe = $exe }
  foreach ($p in $procs) {
    try {
      # 首脚本 + 完整 tail；只有 comfy 可传固定 venv/base 白名单，默认仍是单一 exe。
      $heads = @($commandExe | ForEach-Object { '(?:"' + [regex]::Escape($_) + '"|' + [regex]::Escape($_) + ')' })
      $command = '^\s*(?:' + ($heads -join '|') + ')\s+(?:"' + [regex]::Escape($entry) + '"|' + [regex]::Escape($entry) + ')(?=\s|$)' + $tail
      if (-not $exe -or -not $entry -or -not $p.ExecutablePath -or -not (@($exe) -icontains $p.ExecutablePath) -or
          -not $p.CreationDate -or $p.CommandLine -notmatch $command) { throw '无法证明归属（路径/入口/创建时间不匹配或不可得）' }
      $fresh = @(Get-CimInstance Win32_Process -Filter "ProcessId=$($p.ProcessId)" -ErrorAction Stop)
      # 仅 comfy：原始完整身份通过后，已退出的 venv 垫片不误报失败；查询错误绝不算退出。
      if ($allowExited -and $fresh.Count -eq 0) { continue }
      if ($fresh.Count -ne 1 -or $fresh[0].CreationDate -ne $p.CreationDate -or
          $fresh[0].ExecutablePath -ine $p.ExecutablePath -or $fresh[0].CommandLine -cne $p.CommandLine) { throw '实例已退出、PID 重用或身份变化' }
      $process = Get-Process -Id $p.ProcessId -ErrorAction Stop
      # CIM CreationDate 截断到微秒；只统一精度，不允许任意时间窗口。
      $ticks = $process.StartTime.ToUniversalTime().Ticks
      if (($ticks - ($ticks % 10)) -ne $p.CreationDate.ToUniversalTime().Ticks -or $process.Path -ine $p.ExecutablePath) { throw '进程对象身份不匹配或路径不可得' }
      # ponytail: 复核后仍存在并发退出窗口；不宣称检查与停止完全原子，不按 PID 重试。
      Stop-Process -InputObject $process -Force -ErrorAction Stop
      if (-not $process.WaitForExit(1000)) { throw '停止请求后未确认退出' }
      $stopped++
      $script:totalStopped++
    } catch { $script:retained++; Say ("   保留/未确认停止 $label（pid " + $p.ProcessId + '）：' + $_.Exception.Message) 'Yellow' }
  }
  Say "   $label 停止成功 $stopped / 候选 $($procs.Count)" 'Gray'
  return $stopped
}

function Get-ServicePythonPaths {
  return @(Get-RuntimePython $ROOT)
}

function Get-ServicePythonCommand([string]$entry) {
  $alts = @(Get-ServicePythonPaths | ForEach-Object { '(?:"' + [regex]::Escape($_) + '"|' + [regex]::Escape($_) + ')' })
  return '^\s*(?:' + ($alts -join '|') + ')\s+(?:"' + [regex]::Escape($entry) + '"|' + [regex]::Escape($entry) + ')\s*$'
}

function Invoke-ServiceIdentityQuery($ProcessId) {
  $python = Get-RuntimePython $ROOT
  $helper = Join-Path $ROOT 'scripts\service-process-identity.py'
  # 显式返回退出码；避免 $LASTEXITCODE 跨作用域/上一条命令残留污染判断。
  $global:LASTEXITCODE = -1
  $lines = @(& $python $helper ([string]$ProcessId) 2>$null)
  return [pscustomobject]@{ ExitCode = $global:LASTEXITCODE; Lines = $lines }
}

function Get-ServiceProcessImagePath($process) {
  $result = Invoke-ServiceIdentityQuery $process.Id
  $code = 'null'
  if ($result) { $code = $result.ExitCode }
  if (-not $result -or $result.ExitCode -ne 0) { throw "身份查询失败（退出码 $code）" }
  $lines = @($result.Lines)
  try { $identity = (($lines -join "`n") | ConvertFrom-Json -ErrorAction Stop) } catch { throw '身份查询输出无法解析' }
  if (-not $identity -or [int]$identity.pid -ne [int]$process.Id -or -not $identity.exe -or [string]$identity.creation -notmatch '^\d+$') { throw '身份查询输出不匹配' }
  if ($process.StartTime.ToUniversalTime().ToFileTimeUtc().ToString() -cne [string]$identity.creation) { throw '进程对象创建时间与原生身份不匹配' }
  return [string]$identity.exe
}

function Test-ServiceCandidate($p) {
  $entry = Join-Path $ROOT 'scripts\service-instance.py'
  $command = Get-ServicePythonCommand $entry
  # venv launcher may delegate to its base interpreter; native image + FILETIME below still bind the receipt.
  $childCommand = '^\s*(?:"' + [regex]::Escape([string]$p.ExecutablePath) + '"|' + [regex]::Escape([string]$p.ExecutablePath) + ')\s+(?:"' + [regex]::Escape($entry) + '"|' + [regex]::Escape($entry) + ')\s*$'
  if ($p.CommandLine -notmatch $command -and (-not $p.ExecutablePath -or $p.CommandLine -notmatch $childCommand)) { throw '不是本启动器入口，不能凭模块名认领' }
  $record = Get-Content -LiteralPath (Join-Path $ROOT "data\run\service-$($p.ProcessId).json") -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
  if ($record.pid -ne $p.ProcessId -or $record.root -ine $ROOT -or $record.entry -ine $entry -or
      -not $record.exe -or -not $p.ExecutablePath -or $record.creation -notmatch '^\d+$') { throw '启动记录缺失或身份不匹配' }
  $fresh = @(Get-CimInstance Win32_Process -Filter "ProcessId=$($p.ProcessId)" -ErrorAction Stop)
  if ($fresh.Count -ne 1 -or -not $p.CreationDate -or $fresh[0].CreationDate -ne $p.CreationDate -or
      $fresh[0].ParentProcessId -ne $p.ParentProcessId -or
      $fresh[0].ExecutablePath -ine $p.ExecutablePath -or $fresh[0].CommandLine -cne $p.CommandLine) { throw 'PID 重用或实例变化' }
  $process = Get-Process -Id $p.ProcessId -ErrorAction Stop
  # 与 receipt writer 使用同一 native API；CIM/Process.Path 可能是 junction 别名，且 CIM 只到微秒。
  if ((Get-ServiceProcessImagePath $process) -ine $record.exe -or $process.StartTime.ToUniversalTime().ToFileTimeUtc().ToString() -cne [string]$record.creation) { throw '进程对象创建时间/路径不匹配' }
  return [pscustomobject]@{ Process = $process; Candidate = $p }
}

function Test-ServiceWrapperCandidate($p, $child) {
  $entry = Join-Path $ROOT 'scripts\service-instance.py'
  # 包装父只允许两个白名单解释器；按实际选定的父路径校验，不放宽 receipt/FILETIME/native 身份。
  $parents = @(Get-ServicePythonPaths)
  if (-not $p.ExecutablePath -or -not ($parents | Where-Object { $_ -ieq $p.ExecutablePath }) -or -not $p.CreationDate) { throw '不是白名单内的包装父进程' }
  $parentPath = [string]$p.ExecutablePath
  $command = '^\s*(?:"' + [regex]::Escape($parentPath) + '"|' + [regex]::Escape($parentPath) + ')\s+(?:"' + [regex]::Escape($entry) + '"|' + [regex]::Escape($entry) + ')\s*$'
  if ($p.CommandLine -notmatch $command) { throw '不是白名单内的包装父进程' }
  if ($p.CreationDate.ToUniversalTime() -ge $child.Candidate.CreationDate.ToUniversalTime()) { throw '包装父创建时间不早于子' }
  $fresh = @(Get-CimInstance Win32_Process -Filter "ProcessId=$($p.ProcessId)" -ErrorAction Stop)
  if ($fresh.Count -ne 1 -or $fresh[0].CreationDate -ne $p.CreationDate -or
      $fresh[0].ParentProcessId -ne $p.ParentProcessId -or
      $fresh[0].ExecutablePath -ine $p.ExecutablePath -or $fresh[0].CommandLine -cne $p.CommandLine) { throw '包装父 PID 重用或实例变化' }
  $process = Get-Process -Id $p.ProcessId -ErrorAction Stop
  # 父同样用 native helper + Get-Process exact ticks；CIM 只与自身快照比，不与 FILETIME 混比。
  if ((Get-ServiceProcessImagePath $process) -ine $parentPath) { throw '包装父原生路径不匹配' }
  return [pscustomobject]@{ Process = $process; Candidate = $p; ChildPid = [int]$child.Candidate.ProcessId }
}

function Stop-ServiceInstance {
  try { $candidates = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction Stop | Where-Object { $_.CommandLine -match 'service-instance\.py|-m\s+zhuniao(\s|\.|$)' }) }
  catch { $script:retained++; Say '服务无法枚举，保留' 'Yellow'; return }
  # 先完成全部父/子验证，再停止任意进程。
  $services = @()
  $failures = @()
  foreach ($p in $candidates) {
    try { $services += (Test-ServiceCandidate $p) }
    catch { $failures += [pscustomobject]@{ Candidate = $p; Message = $_.Exception.Message } }
  }
  # venv 垫片父自身不写 receipt：仅认“缺 receipt 且服务校验失败”的父，
  # 且必须是已验证服务子的直接父、命令严格、身份复核通过；坏 receipt 父不得被掩盖。
  $servicePids = @{}
  foreach ($s in $services) { $servicePids[[string]$s.Candidate.ProcessId] = $true }
  $failed = @{}
  foreach ($f in $failures) { $failed[[string]$f.Candidate.ProcessId] = $true }
  $wrappers = @()
  $coveredParents = @{}
  foreach ($p in $candidates) {
    $pkey = [string]$p.ProcessId
    if (-not $failed.ContainsKey($pkey) -or $servicePids.ContainsKey($pkey)) { continue }
    $receipt = Join-Path $ROOT "data\run\service-$($p.ProcessId).json"
    try { if (Test-Path -LiteralPath $receipt -PathType Leaf -ErrorAction Stop) { continue } } catch { continue }
    $children = @($services | Where-Object { $_.Candidate.ParentProcessId -eq $p.ProcessId })
    foreach ($child in $children) {
      try { $wrappers += (Test-ServiceWrapperCandidate $p $child); $coveredParents[$pkey] = $true; break } catch {}
    }
  }
  foreach ($f in $failures) {
    if ($coveredParents.ContainsKey([string]$f.Candidate.ProcessId)) { continue }
    $script:retained++
    Say "服务 pid $($f.Candidate.ProcessId) 保留/未确认停止：$($f.Message)" 'Yellow'
  }
  $stoppedChild = @{}
  foreach ($s in $services) {
    try {
      Stop-Process -InputObject $s.Process -Force -ErrorAction Stop
      if (-not $s.Process.WaitForExit(1000)) { throw '停止请求后未确认退出' }
      $script:totalStopped++
      $stoppedChild[[string]$s.Candidate.ProcessId] = $true
    } catch { $script:retained++; Say "服务 pid $($s.Candidate.ProcessId) 保留/未确认停止：$($_.Exception.Message)" 'Yellow' }
  }
  # 所有 service 停完后才等父自然退出；超时/抛错只保留，不停止父进程。
  foreach ($w in $wrappers) {
    try {
      if (-not ($stoppedChild.ContainsKey([string]$w.ChildPid) -and $w.Process.WaitForExit(1000))) { throw '父进程未随已验证子进程退出' }
    } catch {
      $script:retained++
      Say "服务包装父 pid $($w.Candidate.ProcessId) 保留/未确认退出：$($_.Exception.Message)" 'Yellow'
    }
  }
}

Say '═══════════ 竹鸟 2.0 · 保守关闭 ═══════════' 'Cyan'
if ($RetiredComponent -contains $Component) {
  Say "   $Component 已退役：不枚举、不停止；历史实现与凭据数据保留，本次未做任何进程操作" 'Yellow'
}
if ($Component -in @('all','service')) { Stop-ServiceInstance }
if ($Component -eq 'worker') {
  $script:retained++
  Say '进程内署理请经 UI 调度器停止；未知独立署理不认领' 'Yellow'
}
if ($Component -in @('all','gateway') -and -not $KeepLLBot) {
  # SnowLuma：内置 node + 本目录绝对 index.mjs，且后面没有额外参数；不碰旧网关。
  $SL_NODE = Join-Path $ROOT 'tools\snowluma-v2.1.1\node.exe'
  $SL_ENTRY = Join-Path $ROOT 'tools\snowluma-v2.1.1\index.mjs'
  KillBy "Name='node.exe'" 'snowluma-v2\.1\.1' 'QQ 网关（SnowLuma）' $SL_NODE $SL_ENTRY '\s*$' | Out-Null
  try { $desktop = @(Get-CimInstance Win32_Process -Filter "Name='LuckyLillia.exe' OR Name='pmhq-win-x64.exe'" -ErrorAction Stop); $script:retained += $desktop.Count }
  catch { $script:retained++ }
  Say '旧 LuckyLillia / pmhq / llbot.js 不动（不再尝试停止）；不停止 QQ.exe。' 'Yellow'
}
if ($Component -in @('all','voice')) {
  # 语音工具（GPT-SoVITS api_v2）：只认固定安装的 runtime\python.exe + 绝对 api_v2.py 作为首个脚本参数，
  # 且整条命令行严格是本工具的 -a/-p/-c 形状；-c 只认固定 tts_infer.yaml。不按 python 名全杀。
  # 绑定地址优先用程序传来的；没有就回读插件自己写的 config\voice.json（只做地址校验，不打印原文）。
  # 回读不到、或用户已改地址导致旧实例对不上，都保留报明，不猜、不扩大归属。
  $VOICE_PY = Join-Path $ROOT 'tools/GPT-SoVITS-v2pro/runtime/python.exe'
  $VOICE_ENTRY = Join-Path $ROOT 'tools/GPT-SoVITS-v2pro/api_v2.py'
  $VOICE_CONF = Join-Path $ROOT 'tools/GPT-SoVITS-v2pro/GPT_SoVITS/configs/tts_infer.yaml'
  $voiceHost = $VoiceHost
  $voicePort = $VoicePort
  if (-not $voiceHost -or $voicePort -lt 1 -or $voicePort -gt 65535) {
    try {
      $raw = Get-Content -LiteralPath (Join-Path $ROOT 'config\voice.json') -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
      $url = [string]$raw.base_url
      if ($url -match '^http://(localhost|127\.\d{1,3}\.\d{1,3}\.\d{1,3}|\[::1\]):(\d{1,5})/?$') {
        $voiceHost = $Matches[1]
        $voicePort = [int]$Matches[2]
        if ($voiceHost -eq 'localhost') { $voiceHost = '127.0.0.1' }
        elseif ($voiceHost -eq '[::1]') { $voiceHost = '::1' }
      }
    } catch {}
  }
  if ($voiceHost -eq 'localhost') { $voiceHost = '127.0.0.1' }
  $voiceIp = $null
  $voiceHostOk = [System.Net.IPAddress]::TryParse([string]$voiceHost, [ref]$voiceIp) -and
    [System.Net.IPAddress]::IsLoopback($voiceIp)
  if (-not $voiceHostOk -or $voicePort -lt 1 -or $voicePort -gt 65535) {
    $script:retained++
    Say '   语音工具（GPT-SoVITS）：取不到可核对的绑定地址（或地址已改），保留未停，请手动确认' 'Yellow'
  } else {
    $VOICE_TAIL = '\s+-a\s+' + [regex]::Escape($voiceHost) + '\s+-p\s+' + $voicePort + '\s+-c\s+(?:"' + [regex]::Escape($VOICE_CONF) + '"|' + [regex]::Escape($VOICE_CONF) + ')\s*$'
    KillBy "Name='python.exe'" 'api_v2\.py' '语音工具（GPT-SoVITS）' $VOICE_PY $VOICE_ENTRY $VOICE_TAIL | Out-Null
  }
}
if ($Component -in @('all','comfy')) {
  # 固定安装/固定 base（静态 pyvenv.cfg 已核验）；绝不按任意 pyvenv 配置扩白名单。
  $COMFY_PY = Join-Path $ROOT 'tools\ComfyUI\.venv\Scripts\python.exe'
  $COMFY_BASE = Join-Path $ROOT 'tools\python\cpython-3.12-windows-x86_64-none\python.exe'
  $COMFY_ENTRY = Join-Path $ROOT 'tools\ComfyUI\main.py'
  try {
    $comfyAddr = $ComfyHost
    $comfyNumber = $ComfyPort
    if (-not $PSBoundParameters.ContainsKey('ComfyHost') -and -not $PSBoundParameters.ContainsKey('ComfyPort')) {
      $cfgFile = Join-Path $ROOT 'config\image-generation.json'
      $url = 'http://127.0.0.1:8188'
      # 缺文件用默认；已存在但无法读取/解析/非对象，必须拒绝。
      if (Test-Path -LiteralPath $cfgFile -ErrorAction Stop) {
        $cfgText = Get-Content -LiteralPath $cfgFile -Raw -Encoding UTF8 -ErrorAction Stop
        if ($cfgText.TrimStart() -notlike '{*') { throw '配置不是对象' }
        $cfg = $cfgText | ConvertFrom-Json -ErrorAction Stop
        if ($null -eq $cfg -or $cfg -isnot [pscustomobject]) { throw '配置不是对象' }
        if ($cfg.PSObject.Properties.Name -contains 'comfy_url') {
          if ($cfg.comfy_url -isnot [string]) { throw 'comfy_url 不是字符串' }
          $url = $cfg.comfy_url
        }
      }
      if ($url -cnotmatch '^http://(localhost|127\.0\.0\.1|\[::1\]):([0-9]{1,5})/?$') { throw '地址无效' }
      $comfyAddr = $Matches[1]
      $comfyNumber = [int]$Matches[2]
      if ($comfyAddr -eq '[::1]') { $comfyAddr = '::1' }
    }
    if ($comfyAddr -eq 'localhost') { $comfyAddr = '127.0.0.1' }
    if ($comfyAddr -cnotin @('127.0.0.1','::1') -or $comfyNumber -lt 1 -or $comfyNumber -gt 65535) { throw '绑定地址无效' }
    $COMFY_TAIL = '\s+--listen\s+' + [regex]::Escape($comfyAddr) + '\s+--port\s+' + $comfyNumber + '\s+--reserve-vram\s+1\s+--disable-all-custom-nodes\s+--offline\s+--disable-auto-launch(?:\s+--whitelist-custom-nodes\s+anima-role-ref-kv)?\s*$'
    KillBy "Name='python.exe'" '(?i)ComfyUI[\\/]main\.py|(?:^|\s)["'']?main\.py(?:["'']?\s|$)' 'ComfyUI' @($COMFY_PY,$COMFY_BASE) $COMFY_ENTRY $COMFY_TAIL @($COMFY_PY,$COMFY_BASE) -allowExited | Out-Null
  } catch {
    $script:retained++
    Say '   ComfyUI：地址配置不可用或无效，保留未停' 'Yellow'
  }
}
Say "检查结束：停止命令成功 $script:totalStopped；保留/失败 $script:retained；不保证端口已关闭。" 'Yellow'
if ($ResultJson) { @{ ok = ($script:retained -eq 0); stopped = $script:totalStopped; retained = $script:retained } | ConvertTo-Json -Compress }
