[CmdletBinding()]
param(
    [string]$OutFile = '.\LocalRAGHub.task.xml',
    [string]$TaskName = 'Local RAG Hub',
    [switch]$Register,
    [switch]$Remove,
    [switch]$WithWatchdog
)
$ErrorActionPreference = 'Stop'
if ($Register -and $Remove) { throw 'Choose Register or Remove.' }
$root = Split-Path -Parent $PSScriptRoot
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$workdir = [Security.SecurityElement]::Escape($root)
$python = [Security.SecurityElement]::Escape((Join-Path $root '.venv\Scripts\pythonw.exe'))
$userXml = [Security.SecurityElement]::Escape($user)
$guardName = "$TaskName Watchdog"
function Assert-OwnedTask([string]$Name) {
    $task = Get-ScheduledTask -TaskName $Name -TaskPath '\' -ErrorAction SilentlyContinue
    if ($task -and (@($task.Actions).Count -ne 1 -or
        $task.Actions.Execute -ne (Join-Path $root '.venv\Scripts\pythonw.exe') -or
        $task.Actions.WorkingDirectory -ne $root -or
        $task.Actions.Arguments -notlike '-I -m local_rag_hub *')) {
        throw "A task named '$Name' belongs to a different installation."
    }
    return $task
}
if ($Remove) {
    $guard = Assert-OwnedTask $guardName
    $primary = Assert-OwnedTask $TaskName
    foreach ($name in @($guardName, $TaskName)) {
        if (($name -eq $guardName -and $guard) -or ($name -eq $TaskName -and $primary)) {
            Unregister-ScheduledTask -TaskName $name -TaskPath '\' -Confirm:$false
        }
    }
    exit 0
}

function New-TaskXml([string]$Arguments, [bool]$Watch) {
    $argsXml = [Security.SecurityElement]::Escape($Arguments)
    $repeat = if ($Watch) { '<Repetition><Interval>PT1M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>' } else { '' }
    $restarts = if ($Watch) { '' } else { '<RestartOnFailure><Interval>PT1M</Interval><Count>3</Count></RestartOnFailure>' }
    @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Local RAG Hub for the current Windows user</Description></RegistrationInfo>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled>$repeat<UserId>$userXml</UserId><Delay>PT10S</Delay></LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author"><UserId>$userXml</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <Hidden>true</Hidden>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    $restarts
  </Settings>
  <Actions Context="Author">
    <Exec><Command>$python</Command><Arguments>$argsXml</Arguments><WorkingDirectory>$workdir</WorkingDirectory></Exec>
  </Actions>
</Task>
"@
}

$full = [IO.Path]::GetFullPath($OutFile)
$watchFile = [IO.Path]::ChangeExtension($full, 'watchdog.xml')
$xml = New-TaskXml '-I -m local_rag_hub serve --task-host' $false
$watchXml = ''
Set-Content -LiteralPath $full -Value $xml -Encoding Unicode
Write-Output $xml
if ($WithWatchdog) {
    $watchXml = New-TaskXml ('-I -m local_rag_hub server watchdog --task-name "' + $TaskName + '"') $true
    Set-Content -LiteralPath $watchFile -Value $watchXml -Encoding Unicode
    Write-Output $watchXml
}

if ($Register) {
    $primary = Assert-OwnedTask $TaskName
    $guard = Assert-OwnedTask $guardName
    Register-ScheduledTask -TaskName $TaskName -TaskPath '\' -Xml $xml -Force | Out-Null
    if ($WithWatchdog) {
        Register-ScheduledTask -TaskName $guardName -TaskPath '\' -Xml $watchXml -Force | Out-Null
    } elseif ($guard) {
        Unregister-ScheduledTask -TaskName $guardName -TaskPath '\' -Confirm:$false
    }
    Write-Output "Registered $TaskName for $user."
} else {
    Write-Output 'Not registered. Review the XML and run again with -Register to enable.'
}
