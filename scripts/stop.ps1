[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)
Remove-Item Env:PYTHONPATH,Env:PYTHONHOME -ErrorAction SilentlyContinue
& (Join-Path $PWD '.venv\Scripts\python.exe') -I -m local_rag_hub server stop
exit $LASTEXITCODE
