[CmdletBinding()]
param([string]$OutFile = '.\LocalRAGHubService.xml')
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$directory = [Security.SecurityElement]::Escape($root)
$python = [Security.SecurityElement]::Escape((Join-Path $root '.venv\Scripts\python.exe'))
$xml = @"
<service>
  <id>LocalRAGHub</id>
  <name>Local RAG Hub</name>
  <description>Starts the configured Local RAG Hub instance at boot</description>
  <executable>$python</executable>
  <arguments>-I -m local_rag_hub serve --task-host</arguments>
  <stopexecutable>$python</stopexecutable>
  <stoparguments>-I -m local_rag_hub server stop</stoparguments>
  <stoptimeout>60 sec</stoptimeout>
  <workingdirectory>$directory</workingdirectory>
  <startmode>Automatic</startmode>
  <onfailure action="restart" delay="60 sec"/>
  <log mode="none"/>
</service>
"@
Set-Content -LiteralPath $OutFile -Value $xml -Encoding UTF8
Write-Output $xml
Write-Output 'Preview only. Installing the optional Windows Service requires an elevated terminal and a separately obtained WinSW binary.'
