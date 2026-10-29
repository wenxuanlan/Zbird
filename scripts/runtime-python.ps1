# Use only the environment created for this distribution.
function Get-RuntimePython([string]$ProjectRoot) {
  return (Join-Path $ProjectRoot '.venv\Scripts\python.exe')
}
