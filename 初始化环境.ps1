# Creates only this distribution's environment. Never starts application services.
param([Parameter(Mandatory=$true)][string]$Python312)
$ErrorActionPreference = 'Stop'
$Root = $PSScriptRoot
$Python312 = (Resolve-Path -LiteralPath $Python312 -ErrorAction Stop).Path
if (-not (Test-Path -LiteralPath $Python312 -PathType Leaf)) { throw 'Provide the full path to a system Python 3.12 executable.' }
& $Python312 -I -B -c 'import sys,struct; assert sys.version_info[:2] == (3,12) and struct.calcsize("P") == 8 and sys.prefix == sys.base_prefix, "System Python 3.12 x64 required"'
if ($LASTEXITCODE -ne 0) { throw 'System Python 3.12 x64 verification failed; nothing installed.' }
$Venv = Join-Path $Root '.venv'
if (Test-Path -LiteralPath $Venv) { throw '.venv already exists; not overwriting or adopting an existing environment.' }
& $Python312 -I -B -m venv $Venv
if ($LASTEXITCODE -ne 0) { throw 'Environment creation failed; inspect the partial .venv before retrying.' }
$Python = Join-Path $Venv 'Scripts\python.exe'
& $Python -I -B -c 'import sys,pathlib; assert pathlib.Path(sys.prefix).resolve() == pathlib.Path(sys.argv[1]).resolve() and sys.prefix != sys.base_prefix and sys.version_info[:2] == (3,12)' $Venv
if ($LASTEXITCODE -ne 0) { throw 'Local environment verification failed; dependencies not installed.' }
& $Python -I -B -m pip install -e (Join-Path $Root 'app\zhuniao2')
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed; no service was started.' }
Write-Host 'Environment ready. No application, gateway or model service was started.'
Write-Host 'Keep the system Python installation in place; this .venv depends on it.'
