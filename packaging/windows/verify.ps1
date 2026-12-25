# Run only on a trusted, freshly built installer in a separate PowerShell process.
param([Parameter(Mandatory=$true)][string]$Build)
$ErrorActionPreference = 'Stop'
$buildDir = (Resolve-Path -LiteralPath $Build).Path
$source = Join-Path $buildDir 'Zbird-2.7.2-Windows-x64-Setup.exe'
$work = Join-Path ([IO.Path]::GetTempPath()) ('ZbirdAcceptance-2.7-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $work | Out-Null
$env:TEMP = $work
$env:TMP = $work
$installer = Join-Path $work 'Setup.exe'
Copy-Item -LiteralPath $source -Destination $installer
if ((Get-FileHash $source).Hash -ne (Get-FileHash $installer).Hash) { throw 'Installer copy mismatch' }
$target = Join-Path $work 'Zbird-verify-2.7'
Write-Host "Isolated test in $work"

function Run([string]$path, [string]$arguments, [string]$stage) {
    $proc = Start-Process -WindowStyle Hidden -FilePath $path -WorkingDirectory $work -ArgumentList $arguments -PassThru
    if (!$proc.WaitForExit(180000) -or $proc.ExitCode -ne 0) { throw "$stage failed: $($proc.ExitCode)" }
    Write-Host "PASS $stage"
}

Run $installer '/S /VERIFYONLY' 'silent install'
$manifest = Join-Path $target 'manifest.sha256'
if ((Get-FileHash $manifest).Hash -ne (Get-FileHash "$buildDir/payload/manifest.sha256").Hash) { throw 'Manifest mismatch' }
$entries = Get-Content -Encoding UTF8 -LiteralPath $manifest
foreach ($line in $entries) {
    if ($line -notmatch '^([a-f0-9]{64})  (.+)$') { throw 'Invalid manifest' }
    $expected = $Matches[1]
    if ((Get-FileHash -LiteralPath (Join-Path $target $Matches[2])).Hash -ne $expected) { throw "Invalid content: $line" }
}
if ((Get-ChildItem $target -File -Recurse -Force).Count -ne $entries.Count + 2) { throw 'Unexpected installed files' }
Write-Host "PASS $($entries.Count) payload hashes, manifest and uninstaller"
Run "$target/desktop/Zbird.exe" '--verify-install' 'embedded desktop'
$log = Get-Content -Path "$work/Zbird-check-2.7-*/logs/desktop.log" -Encoding UTF8
if (!($log -match 'PASS desktop') -or !($log -match 'backend stopped: 0')) { throw 'Desktop verification incomplete' }
if (!($log -match ' (PASS routines: memory \+ associations|SKIP routines: worker_enabled=false)$')) {
    throw 'Routine verification incomplete'
}
$log
$db = (Get-Item "$work/Zbird-check-2.7-*/data/zhuniao.db").FullName
if (!$db) { throw 'Missing new user database' }
$before = (Get-FileHash $db).Hash
Run "$target/Uninstall.exe" '/S' 'uninstaller launch'
for ($n=0; $n -lt 120 -and (Test-Path -LiteralPath $target); $n++) { Start-Sleep -Milliseconds 500 }
if (Test-Path -LiteralPath $target) { throw 'Uninstall incomplete' }
if ((Get-FileHash $db).Hash -ne $before) { throw 'User database changed during uninstall' }
Write-Host 'PASS uninstall retained user data'
