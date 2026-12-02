<#
.SYNOPSIS
  Calls /health and /ready of a running Local RAG Hub (default http://127.0.0.1:8792). Exit code 0 = healthy.
#>
[CmdletBinding()]
param([string]$Url = '')
$ErrorActionPreference = 'Stop'
if (-not $Url) {
    $port = if ($env:LRH_PORT) { $env:LRH_PORT } else { '8792' }
    $Url = "http://127.0.0.1:$port"
}
$Url = $Url.TrimEnd('/')
try {
    $h = Invoke-RestMethod -Uri "$Url/health" -TimeoutSec 5
    $r = Invoke-RestMethod -Uri "$Url/ready" -TimeoutSec 5
} catch {
    Write-Host "UNHEALTHY: $Url is not reachable ($($_.Exception.GetType().Name))"
    exit 1
}
Write-Host "health: $($h.status) (version $($h.version)); ready: $($r.ready); needs_setup: $($r.needs_setup)"
if ($h.status -eq 'ok' -and $r.ready) { exit 0 } else { exit 1 }
