[CmdletBinding()]
param([switch]$Foreground)
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)
Remove-Item Env:PYTHONPATH,Env:PYTHONHOME -ErrorAction SilentlyContinue
$python = Join-Path $PWD '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) { throw 'Run scripts\install.cmd first.' }
$mode = if ($Foreground) { '--foreground' } else { '--background' }
& $python -I -m local_rag_hub server start $mode
exit $LASTEXITCODE
