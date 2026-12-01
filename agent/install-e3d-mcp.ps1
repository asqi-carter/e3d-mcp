<#
.SYNOPSIS
  Installs the e3d-mcp service on the Emulate3D box as the scheduled task 'e3d-mcp'.
.DESCRIPTION
  Run this first (install, then start-e3d.ps1, then ci validation).
  - Requires -RepoDir to be an existing git checkout (exit 1 otherwise). It never clones and never handles
    credentials: put the checkout there yourself.
  - Creates %LOCALAPPDATA%\e3d-mcp\venv if missing and runs `pip install -e .` in it. The venv and the .cmd live
    outside the checkout on purpose: Gate 1 of ci\validate-win.ps1 runs `git clean -fdx` in the checkout, which
    would delete them. The checkout is only the `pip install -e .` source.
  - Writes %LOCALAPPDATA%\e3d-mcp\run-e3d-mcp.cmd (sets E3D_BIND=127.0.0.1 and E3D_PORT, runs the venv's e3d-mcp, appends
    output to %LOCALAPPDATA%\e3d-mcp\service.log).
  - Registers the scheduled task 'e3d-mcp' (current user, at logon, interactive, restart on failure, no time
    limit) and starts it.
  - With -Verify, waits for e3d_health over MCP HTTP on 127.0.0.1:<Port> (exit 3 if it never answers).
  - Stop-E3dService stops the task and also the process listening on -Port when its path is under
    %LOCALAPPDATA%\e3d-mcp\venv (install and -Uninstall both use it).
  - With -Uninstall, only stops and removes the task (the venv, the .cmd and the log stay).
  Exit codes: 0 ok, 1 usage or prerequisite, 2 install step failed, 3 health check failed.
  Status: pending bench verification on the Emulate3D box (the sandbox has no Windows or PowerShell).
#>
[CmdletBinding()]
param(
  [string]$RepoDir = (Join-Path $env:USERPROFILE 'e3d-mcp'),
  [int]$Port = 8786,
  [switch]$Uninstall,
  [switch]$Verify
)
$ErrorActionPreference = 'Stop'

$EXIT_OK      = 0
$EXIT_USAGE   = 1
$EXIT_INSTALL = 2
$EXIT_HEALTH  = 3

$TaskName = 'e3d-mcp'

function Fail([int]$Code, [string]$Message) {
  [Console]::Error.WriteLine("install-e3d-mcp: $Message")
  exit $Code
}

function Get-ExistingTask {
  return (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)
}

function Stop-E3dService([string]$TaskName = 'e3d-mcp', [int]$Port = 8786) {
  # Stops the scheduled task, then the service still listening on $Port (stopping the task leaves it running and
  # locks e3d-mcp.exe). The 8786 owner is the base Python312\python.exe, a child of the venv python, itself a
  # child of e3d-mcp.exe, so the owner's image is NOT under the venv: walk ParentProcessId via Win32_Process
  # (max 5 levels) and stop the topmost ancestor whose image is under %LOCALAPPDATA%\e3d-mcp\venv with
  # `taskkill /T /F /PID` (kills its whole tree). A chain with no venv ancestor is never touched.
  # Never throws; returns the stopped PIDs.
  $stopped = @()
  try {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
      Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    }
  } catch { }
  try {
    $root = (Join-Path $env:LOCALAPPDATA 'e3d-mcp\venv').TrimEnd('\') + '\'
    $owners = @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue |
      ForEach-Object { $_.OwningProcess } | Sort-Object -Unique)
    foreach ($ownerPid in $owners) {
      $top = $null
      $seen = @{}
      $cur = [int]$ownerPid
      for ($level = 0; $level -le 5 -and $cur -gt 0 -and -not $seen.ContainsKey($cur); $level++) {
        $seen[$cur] = $true
        $proc = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId = $cur" -ErrorAction SilentlyContinue
        if (-not $proc) { break }
        if ($proc.ExecutablePath -and $proc.ExecutablePath.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) { $top = $proc }
        $cur = [int]$proc.ParentProcessId
      }
      if ($top) {
        & taskkill.exe /T /F /PID $top.ProcessId 2>&1 | Out-Null
        $stopped += [int]$top.ProcessId
      }
    }
  } catch { }
  return $stopped
}

function Invoke-Native([string]$Exe, [string[]]$ArgList) {
  # Runs a native command, returns @{code; out}. stderr is merged; never throws.
  $old = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try {
    $out = (& $Exe @ArgList 2>&1 | Out-String)
    $code = $LASTEXITCODE
  } catch {
    $out = $_.Exception.Message
    $code = 255
  } finally {
    $ErrorActionPreference = $old
  }
  return @{ code = $code; out = $out.Trim() }
}

function Tail([string]$Text, [int]$N = 400) {
  if ($null -eq $Text) { return '' }
  if ($Text.Length -le $N) { return $Text }
  return $Text.Substring($Text.Length - $N)
}

function Read-McpBody($Response) {
  # Returns the JSON-RPC messages in an HTTP response (plain JSON or an SSE stream).
  $text = $Response.Content
  if ($text -is [byte[]]) { $text = [Text.Encoding]::UTF8.GetString($text) }
  if ([string]::IsNullOrWhiteSpace($text)) { return @() }
  $ctype = [string]@($Response.Headers['Content-Type'])[0]
  if ($ctype -like '*text/event-stream*') {
    $msgs = @()
    $data = New-Object System.Collections.ArrayList
    foreach ($line in (($text -split "`r?`n") + @(''))) {
      if ($line.StartsWith('data:')) { [void]$data.Add($line.Substring(5).TrimStart()) }
      elseif ($line -eq '' -and $data.Count -gt 0) {
        try { $msgs += , ($data -join "`n" | ConvertFrom-Json) } catch { }
        $data.Clear()
      }
    }
    return $msgs
  }
  return @($text | ConvertFrom-Json)
}

function Invoke-McpTool([string]$Url, [string]$Tool, $ToolArgs, [int]$TimeoutSec = 30) {
  # Streamable-HTTP MCP call: initialize, notifications/initialized, tools/call. Returns the tool result
  # object. Throws when the endpoint does not answer.
  $proto = '2025-06-18'
  $headers = @{ Accept = 'application/json, text/event-stream' }
  if ($env:E3D_TOKEN) { $headers['Authorization'] = "Bearer $($env:E3D_TOKEN)" }
  $post = {
    param($Payload, $Hdrs)
    $bytes = [Text.Encoding]::UTF8.GetBytes(($Payload | ConvertTo-Json -Depth 8 -Compress))
    Invoke-WebRequest -Uri $Url -Method Post -Body $bytes -ContentType 'application/json' -Headers $Hdrs -UseBasicParsing -TimeoutSec $TimeoutSec
  }
  $init = @{ jsonrpc = '2.0'; id = 1; method = 'initialize'; params = @{ protocolVersion = $proto; capabilities = @{}; clientInfo = @{ name = 'install-e3d-mcp'; version = '0' } } }
  $r = & $post $init $headers
  $sid = [string]@($r.Headers['Mcp-Session-Id'])[0]
  if ($sid) { $headers['Mcp-Session-Id'] = $sid; $headers['MCP-Protocol-Version'] = $proto }
  [void](& $post @{ jsonrpc = '2.0'; method = 'notifications/initialized' } $headers)
  $r = & $post @{ jsonrpc = '2.0'; id = 2; method = 'tools/call'; params = @{ name = $Tool; arguments = $ToolArgs } } $headers
  foreach ($m in (Read-McpBody $r)) {
    if ($m.id -eq 2) {
      if ($m.error) { throw "tools/call failed: $($m.error | ConvertTo-Json -Compress)" }
      if ($m.result.structuredContent) { return $m.result.structuredContent }
      $txt = (@($m.result.content) | Where-Object { $_.type -eq 'text' } | ForEach-Object { $_.text }) -join ''
      try { return ($txt | ConvertFrom-Json) } catch { return @{ text = $txt } }
    }
  }
  throw 'no response to tools/call'
}

if ($Port -lt 1 -or $Port -gt 65535) { Fail $EXIT_USAGE "-Port must be 1..65535, got $Port" }

# ---- -Uninstall: stop and remove the task only ----------------------------------------------------
if ($Uninstall) {
  try {
    if (Get-ExistingTask) {
      [void](Stop-E3dService $TaskName $Port)
      Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
      Write-Host "removed scheduled task $TaskName"
    } else {
      Write-Host "scheduled task $TaskName not present; nothing to remove"
    }
  } catch {
    Fail $EXIT_INSTALL "could not remove task ${TaskName}: $($_.Exception.Message)"
  }
  exit $EXIT_OK
}

# ---- prerequisites ----------------------------------------------------------------------------------
if (-not (Test-Path (Join-Path $RepoDir '.git'))) {
  Fail $EXIT_USAGE "$RepoDir is not a git checkout (this script never clones; put the checkout there first)"
}
if (-not (Test-Path (Join-Path $RepoDir 'pyproject.toml'))) {
  Fail $EXIT_USAGE "$RepoDir has no pyproject.toml"
}
# The venv and the launcher live outside the checkout (git clean -fdx in the checkout must not reach them).
$LogDir   = Join-Path $env:LOCALAPPDATA 'e3d-mcp'
$Venv     = Join-Path $LogDir 'venv'
$VenvPy   = Join-Path $Venv 'Scripts\python.exe'
$VenvExe  = Join-Path $Venv 'Scripts\e3d-mcp.exe'
$RunCmd   = Join-Path $LogDir 'run-e3d-mcp.cmd'
if (-not (Get-Command python -ErrorAction SilentlyContinue) -and -not (Test-Path $VenvPy)) {
  Fail $EXIT_USAGE "python is not on PATH and there is no venv yet ($Venv)"
}

# ---- venv + pip install -e . --------------------------------------------------------------------------
try {
  # A running service locks e3d-mcp.exe while pip rewrites it, so stop the task and the listener first.
  [void](Stop-E3dService $TaskName $Port)
  New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
  if (-not (Test-Path $VenvPy)) {
    Write-Host "creating $Venv"
    $r = Invoke-Native 'python' @('-m', 'venv', $Venv)
    if ($r.code -ne 0 -or -not (Test-Path $VenvPy)) { Fail $EXIT_INSTALL "python -m venv failed ($($r.code)): $(Tail $r.out)" }
  }
  Write-Host 'pip install -e .'
  Push-Location $RepoDir
  try { $r = Invoke-Native $VenvPy @('-m', 'pip', 'install', '-e', '.', '--quiet') } finally { Pop-Location }
  if ($r.code -ne 0) { Fail $EXIT_INSTALL "pip install -e . failed ($($r.code)): $(Tail $r.out)" }
  if (-not (Test-Path $VenvExe)) { Fail $EXIT_INSTALL "pip install succeeded but $VenvExe is missing" }
} catch {
  Fail $EXIT_INSTALL "venv/pip step failed: $($_.Exception.Message)"
}

# ---- run-e3d-mcp.cmd ----------------------------------------------------------------------------------
try {
  New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
  $lines = @(
    '@echo off',
    'rem Generated by agent\install-e3d-mcp.ps1; re-run the installer to regenerate.',
    'set E3D_BIND=127.0.0.1',
    "set E3D_PORT=$Port",
    'if not exist "%LOCALAPPDATA%\e3d-mcp" mkdir "%LOCALAPPDATA%\e3d-mcp"',
    ('"{0}" >> "%LOCALAPPDATA%\e3d-mcp\service.log" 2>&1' -f $VenvExe)
  )
  [IO.File]::WriteAllText($RunCmd, (($lines -join "`r`n") + "`r`n"), (New-Object Text.ASCIIEncoding))
  Write-Host "wrote $RunCmd"
} catch {
  Fail $EXIT_INSTALL "could not write ${RunCmd}: $($_.Exception.Message)"
}

# ---- scheduled task ---------------------------------------------------------------------------------------
try {
  # Process identity, not env vars: over ssh USERDOMAIN is WORKGROUP, which Register-ScheduledTask rejects.
  $user      = [Security.Principal.WindowsIdentity]::GetCurrent().Name
  $action    = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument ('/c "{0}"' -f $RunCmd) -WorkingDirectory $RepoDir
  $trigger   = New-ScheduledTaskTrigger -AtLogOn -User $user
  $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
  $settings  = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
                 -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
                 -StartWhenAvailable -MultipleInstances IgnoreNew
  Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Description 'e3d-mcp service (streamable HTTP MCP for Emulate3D)' -Force | Out-Null
  Start-ScheduledTask -TaskName $TaskName
  Write-Host "registered and started scheduled task $TaskName (user $user, port $Port)"
} catch {
  Fail $EXIT_INSTALL "scheduled task step failed: $($_.Exception.Message)"
}

# ---- -Verify --------------------------------------------------------------------------------------------------
if ($Verify) {
  $url = "http://127.0.0.1:$Port/mcp"
  $deadline = (Get-Date).AddSeconds(60)
  $health = $null
  while ((Get-Date) -lt $deadline) {
    try { $health = Invoke-McpTool $url 'e3d_health' @{} 10 } catch { $health = $null }
    if ($null -ne $health) { break }
    Start-Sleep -Seconds 2
  }
  if ($null -eq $health) { Fail $EXIT_HEALTH "e3d_health did not answer on $url within 60 s (see $LogDir\service.log)" }
  Write-Host "e3d_health answered on $url"
}
exit $EXIT_OK
