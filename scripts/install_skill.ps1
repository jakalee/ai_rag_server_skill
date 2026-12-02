<#
.SYNOPSIS
  Copies the local-rag-hub agent skill into a skills folder of YOUR choice (Hermes, Claude, ...).
  Preview by default; -Apply copies; an existing destination is never overwritten.

.EXAMPLE
  scripts\install_skill.ps1 -Target "$HOME\.claude\skills"            # preview only
  scripts\install_skill.ps1 -Target "$HOME\.claude\skills" -Apply     # copy (fails if the skill already exists there)
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Target,
    [switch]$Apply
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$source = Join-Path $root 'skills\local-rag-hub'
if (-not (Test-Path (Join-Path $source 'SKILL.md'))) { Write-Error "skill source not found: $source"; exit 1 }

$dest = Join-Path ([System.IO.Path]::GetFullPath($Target)) 'local-rag-hub'
Write-Host "Skill source : $source"
Write-Host "Destination  : $dest"
Write-Host 'Files that would be copied:'
Get-ChildItem -Path $source -Recurse -File | ForEach-Object {
    Write-Host ('  ' + $_.FullName.Substring($source.Length + 1))
}

if (Test-Path $dest) {
    Write-Error "Destination already exists: $dest - refusing to overwrite. Remove or rename it yourself if you want a fresh copy."
    exit 1
}
if (-not $Apply) {
    Write-Host 'Preview only. Re-run with -Apply to copy.'
    exit 0
}
New-Item -ItemType Directory -Force -Path ([System.IO.Path]::GetFullPath($Target)) | Out-Null
Copy-Item -Path $source -Destination $dest -Recurse
Write-Host "Installed the skill to $dest"
exit 0
