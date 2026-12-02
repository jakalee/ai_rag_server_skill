<#
.SYNOPSIS
  Installs Local RAG Hub into a project-local virtual environment (.venv). No administrator rights, no global changes.

.DESCRIPTION
  1. finds Python 3.11+ (or uses -Python),
  2. creates .venv and installs the pinned-range requirements,
  3. creates .env from .env.example (only if .env does not exist),
  4. runs `local_rag_hub init` (creates the data folder, the database and the API key files; key values are not printed).

.PARAMETER Python
  Path to a Python 3.11+ executable. Default: auto-detect (py -3.13/-3.12/-3.11, then python).
.PARAMETER WithOptional
  Also install requirements-optional.txt (pypdf, paramiko, playwright, olefile, mcp, chromadb, sentence-transformers).
  These are large; install only what you need. Without them, the matching features show as "not active" in the UI.
#>
[CmdletBinding()]
param(
    [string]$Python = '',
    [switch]$WithOptional,
    [switch]$UseExistingDependencies
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

# another Python's packages must never leak into this installation
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue

function Test-Python([string]$Exe, [string[]]$Extra) {
    try {
        $v = & $Exe @Extra -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        return ($LASTEXITCODE -eq 0 -and [version]$v -ge [version]'3.11')
    } catch { return $false }
}

$candidates = @()
if ($Python) { $candidates += , @($Python, @()) }
else {
    foreach ($ver in '-3.13', '-3.12', '-3.11') { $candidates += , @('py', @($ver)) }
    $candidates += , @('python', @())
}
$exe = $null; $extra = @()
foreach ($c in $candidates) {
    if (Test-Python $c[0] $c[1]) { $exe = $c[0]; $extra = $c[1]; break }
}
if (-not $exe) { Write-Error 'Python 3.11 or newer was not found. Install it from python.org or pass -Python <path>.'; exit 1 }

$venvPy = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $venvPy)) {
    Write-Host 'Creating virtual environment .venv ...'
    & $exe @extra -m venv (Join-Path $root '.venv')
    if ($LASTEXITCODE -ne 0) { Write-Error 'venv creation failed'; exit 1 }
}

if (-not $UseExistingDependencies) {
    Write-Host 'Installing requirements ...'
    & $venvPy -I -m pip install --disable-pip-version-check -r (Join-Path $root 'requirements.txt')
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
}
if ($WithOptional) {
    & $venvPy -m pip install --disable-pip-version-check -r (Join-Path $root 'requirements-optional.txt')
    if ($LASTEXITCODE -ne 0) { Write-Error 'optional requirements failed'; exit 1 }
}
if ($UseExistingDependencies) {
    & $venvPy -I -m pip check
    if ($LASTEXITCODE -ne 0) { throw 'The existing environment has incompatible dependencies.' }
    & $venvPy -I -c "import fastapi, uvicorn, httpx, mcp, tzdata"
    if ($LASTEXITCODE -ne 0) { throw 'The existing environment is missing a runtime dependency.' }
} else {
    & $venvPy -I -m pip install --disable-pip-version-check --no-deps -e $root
    if ($LASTEXITCODE -ne 0) { throw 'Editable installation failed.' }
}

$envFile = Join-Path $root '.env'
if (-not (Test-Path $envFile)) {
    Copy-Item (Join-Path $root '.env.example') $envFile
    Write-Host 'Created .env from .env.example (edit LRH_ALLOWED_ROOTS to allow local folders).'
}

& $venvPy -I -m local_rag_hub init
if ($LASTEXITCODE -ne 0) { Write-Error 'init failed'; exit 1 }

Write-Host ''
Write-Host 'Done. Next steps:'
Write-Host '  1. edit .env: set LRH_ALLOWED_ROOTS to the folders the server may read'
Write-Host '  2. .venv\Scripts\raghub.exe admin create'
Write-Host '  3. scripts\start.cmd and open http://127.0.0.1:8792/admin'
exit 0
