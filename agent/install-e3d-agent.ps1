<#
.SYNOPSIS
  Installs e3d-agent into ~\.e3d-agent\ (script, mcp.json, e3d-agent.cmd shim).
.DESCRIPTION
  Copies e3d-agent.ps1 and mcp.json next to the state files and writes a small e3d-agent.cmd launcher.
  Re-running upgrades in place; session state (*.sid, *.sid.history, *.stream.jsonl) is never touched.
  With -AddToPath the install directory is added to the user PATH.
  With -Verify it runs `e3d-agent.ps1 -Check` afterwards (needs the service and Demo3D up).
#>
[CmdletBinding()]
param(
  [string]$InstallDir,
  [switch]$AddToPath,
  [switch]$Echo,
  [switch]$Verify
)
$ErrorActionPreference = 'Stop'

if (-not $InstallDir) { $InstallDir = Join-Path ([Environment]::GetFolderPath('UserProfile')) '.e3d-agent' }
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
foreach ($f in 'e3d-agent.ps1', 'mcp.json') {
  if (-not (Test-Path (Join-Path $here $f))) { [Console]::Error.WriteLine("install: missing $f next to the installer"); exit 1 }
}

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
foreach ($f in 'e3d-agent.ps1', 'mcp.json') { Copy-Item -Force (Join-Path $here $f) (Join-Path $InstallDir $f) }

$shim = "@echo off`r`npowershell -NoProfile -ExecutionPolicy Bypass -File `"%~dp0e3d-agent.ps1`" %*`r`n"
[IO.File]::WriteAllText((Join-Path $InstallDir 'e3d-agent.cmd'), $shim, (New-Object Text.ASCIIEncoding))

if ($AddToPath) {
  $cur = [Environment]::GetEnvironmentVariable('Path', 'User')
  if (($cur -split ';') -notcontains $InstallDir) {
    [Environment]::SetEnvironmentVariable('Path', ($cur.TrimEnd(';') + ';' + $InstallDir), 'User')
    Write-Host "added $InstallDir to the user PATH (open a new shell)"
  }
}
Write-Host "installed e3d-agent to $InstallDir"

if ($Verify) {
  $a = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $InstallDir 'e3d-agent.ps1'), '-Check')
  if ($Echo) { $a += '-Echo' }
  & powershell @a
  exit $LASTEXITCODE
}
exit 0
