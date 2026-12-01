<#
.SYNOPSIS
  Live validation driver for e3d-mcp on the Emulate3D host (run by ci/win-validate.sh over ssh).
.DESCRIPTION
  Five gates, each recorded as {name, ok, detail}. The last stdout line is
  RESULT_JSON:{"sha":..., "gates":[{"name":..,"ok":..,"detail":..}], "ok":..}
  A failed gate stops the later ones (they are reported as skipped, ok=false).
  The driver only OPENS e3d-ci-base.demo3d: it never saves over it and never touches the
  e3d-night or mcp-base files.
.PARAMETER Sha
  Commit to validate.
.PARAMETER McpCall
  Path of the copied mcpcall.py.
.NOTES
  When E3D_MCP_TIMEOUT_S is set, every mcpcall.py call gets --timeout $env:E3D_MCP_TIMEOUT_S (default 1800 s).
#>
param(
  [Parameter(Mandatory = $true)][string]$Sha,
  [Parameter(Mandatory = $true)][string]$McpCall
)

$ErrorActionPreference = 'Continue'

$RepoDir   = if ($env:E3D_REPO_DIR) { $env:E3D_REPO_DIR } else { Join-Path $env:USERPROFILE 'e3d-mcp' }
$TaskName  = 'e3d-mcp'
# Python: E3D_CI_PYTHON wins; else the venv made by agent\install-e3d-mcp.ps1 when it exists; else PATH python.
# The venv lives in %LOCALAPPDATA%\e3d-mcp\venv, outside the checkout, so Gate 1's `git clean -fdx` cannot delete it.
$VenvPy    = Join-Path $env:LOCALAPPDATA 'e3d-mcp\venv\Scripts\python.exe'
$Py        = if ($env:E3D_CI_PYTHON) { $env:E3D_CI_PYTHON } elseif (Test-Path $VenvPy) { $VenvPy } else { 'python' }
$Desktop   = [Environment]::GetFolderPath('Desktop')
$CiBase    = Join-Path $Desktop 'e3ddemos\e3d-ci-base.demo3d'
# CI-only visual inside e3d-ci-base.demo3d, used for the e3d_set round trip.
$CiVisual  = if ($env:E3D_CI_VISUAL) { $env:E3D_CI_VISUAL } else { 'CI_Probe' }
$CiProp    = if ($env:E3D_CI_PROPERTY) { $env:E3D_CI_PROPERTY } else { 'Width' }

# Gate names (contractual; ci tests look for these strings).
$G1 = 'checkout_install'
$G2 = 'service_restart_version'
$G3 = 'demo3d_responding'
$G4 = 'document_open_bridge_ensure'
$G5 = 'live_contract_checks'

$Gates = New-Object System.Collections.ArrayList

function Add-Gate([string]$Name, [bool]$Ok, [string]$Detail) {
  [void]$Gates.Add([ordered]@{ name = $Name; ok = $Ok; detail = $Detail })
  Write-Host ("gate {0}: {1} - {2}" -f $Name, $(if ($Ok) { 'ok' } else { 'FAIL' }), $Detail)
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

function Tail([string]$Text, [int]$N = 300) {
  if ($null -eq $Text) { return '' }
  if ($Text.Length -le $N) { return $Text }
  return $Text.Substring($Text.Length - $N)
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

function Call-Mcp([string]$Tool, $ToolArgs) {
  # Calls mcpcall.py with the args in a temp file (@file avoids PowerShell quote stripping).
  # Returns the parsed result object, or $null when the call itself failed.
  $tmp = Join-Path ([IO.Path]::GetTempPath()) ("e3d-ci-args-{0}.json" -f ([guid]::NewGuid().ToString('N')))
  try {
    [IO.File]::WriteAllText($tmp, ($ToolArgs | ConvertTo-Json -Depth 8 -Compress), (New-Object Text.UTF8Encoding($false)))
    # E3D_MCP_TIMEOUT_S (when set) is passed through to mcpcall.py as --timeout; a bad value is its usage error (exit 2).
    $mcpArgs = @($McpCall)
    if ($env:E3D_MCP_TIMEOUT_S) { $mcpArgs += @('--timeout', $env:E3D_MCP_TIMEOUT_S) }
    $mcpArgs += @($Tool, "@$tmp")
    $r = Invoke-Native $Py $mcpArgs
    if ($r.code -ne 0) { return $null }
    try { return ($r.out | ConvertFrom-Json) } catch { return $null }
  } finally {
    Remove-Item -Force -ErrorAction SilentlyContinue $tmp
  }
}

function Is-Refusal($Res, [string]$Code) {
  return ($null -ne $Res -and $Res.status -eq 'error' -and $Res.code -eq $Code)
}

function Finish {
  $allOk = $true
  foreach ($g in $Gates) { if (-not $g.ok) { $allOk = $false } }
  if ($Gates.Count -lt 5) { $allOk = $false }
  $result = [ordered]@{ sha = $Sha; gates = @($Gates); ok = $allOk }
  Write-Host ('RESULT_JSON:' + ($result | ConvertTo-Json -Depth 6 -Compress))
  if ($allOk) { exit 0 } else { exit 1 }
}

function Skip-Rest([string[]]$Names) {
  foreach ($n in $Names) { Add-Gate $n $false 'skipped: an earlier gate failed' }
}

# ---- Gate 1: clean checkout of the sha + pip install -e . -------------------------------
$detail = ''
$ok = $false
if (-not (Test-Path (Join-Path $RepoDir '.git'))) {
  $detail = "no git checkout at $RepoDir"
} else {
  Push-Location $RepoDir
  try {
    # the running e3d-mcp.exe is locked and would make pip install -e . fail: stop the task and the service first
    [void](Stop-E3dService $TaskName)
    $steps = @(
      @('git', @('fetch', '--prune', '--force', 'origin', '+refs/heads/*:refs/remotes/origin/*')),
      @('git', @('checkout', '--force', '--detach', $Sha)),
      @('git', @('reset', '--hard', $Sha)),
      # the venv and run-e3d-mcp.cmd live in %LOCALAPPDATA%\e3d-mcp, outside the checkout, so clean cannot reach them;
      # keep *.egg-info because the editable install points at it
      @('git', @('clean', '-fdx', '-e', '*.egg-info')),
      @($Py, @('-m', 'pip', 'install', '-e', '.', '--quiet'))
    )
    $ok = $true
    foreach ($s in $steps) {
      $r = Invoke-Native $s[0] $s[1]
      if ($r.code -ne 0) {
        $ok = $false
        $detail = "{0} {1} exited {2}: {3}" -f $s[0], ($s[1] -join ' '), $r.code, (Tail $r.out)
        break
      }
    }
    if ($ok) {
      $head = (Invoke-Native 'git' @('rev-parse', 'HEAD')).out
      if (-not $head.StartsWith($Sha.ToLower()) -and -not $Sha.ToLower().StartsWith($head.Substring(0, [Math]::Min(7, $head.Length)))) {
        $ok = $false
        $detail = "HEAD is $head, expected $Sha"
      } else {
        $detail = "HEAD $head; pip install -e . ok"
      }
    }
  } finally {
    Pop-Location
  }
}
Add-Gate $G1 $ok $detail
if (-not $ok) { Skip-Rest @($G2, $G3, $G4, $G5); Finish }

# ---- Gate 2: restart scheduled task + service_version matches service/__init__.py -------
$expected = $null
$initPy = Join-Path $RepoDir 'service\__init__.py'
if (Test-Path $initPy) {
  $m = [regex]::Match((Get-Content -Raw $initPy), '__version__\s*=\s*["'']([^"'']+)["'']')
  if ($m.Success) { $expected = $m.Groups[1].Value }
}
$ok = $false
if (-not $expected) {
  $detail = 'cannot read __version__ from service/__init__.py'
} else {
  try {
    [void](Stop-E3dService $TaskName)
    Start-Sleep -Seconds 2
    Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop
    $health = $null
    $deadline = (Get-Date).AddSeconds(45)
    while ((Get-Date) -lt $deadline) {
      Start-Sleep -Seconds 2
      $health = Call-Mcp 'e3d_health' @{}
      if ($null -ne $health -and $health.service_version) { break }
    }
    if ($null -eq $health -or -not $health.service_version) {
      $detail = "e3d_health did not answer within 45 s after restarting task $TaskName"
    } elseif ($health.service_version -ne $expected) {
      $detail = "service_version $($health.service_version) != expected $expected"
    } else {
      $ok = $true
      $detail = "service_version $expected"
    }
  } catch {
    $detail = "scheduled task ${TaskName}: $($_.Exception.Message)"
  }
}
Add-Gate $G2 $ok $detail
if (-not $ok) { Skip-Rest @($G3, $G4, $G5); Finish }

# ---- Gate 3: Demo3D Responding and :9080 answering -------------------------------------
$ok = $false
$procs = @(Get-Process -Name 'Demo3D' -ErrorAction SilentlyContinue)
if ($procs.Count -eq 0) {
  $detail = 'Demo3D process not running'
} elseif (-not ($procs | Where-Object { $_.Responding })) {
  $detail = 'Demo3D is not Responding'
} else {
  $tcp = New-Object Net.Sockets.TcpClient
  try {
    $iar = $tcp.BeginConnect('127.0.0.1', 9080, $null, $null)
    $conn = $iar.AsyncWaitHandle.WaitOne(5000) -and $tcp.Connected
  } catch { $conn = $false } finally { $tcp.Close() }
  $health = Call-Mcp 'e3d_health' @{}
  if (-not $conn) {
    $detail = 'Demo3D Responding, but nothing listens on 127.0.0.1:9080'
  } elseif ($null -eq $health -or $health.upstream_reachable -ne $true) {
    $detail = 'Demo3D Responding, :9080 open, but e3d_health.upstream_reachable is not true'
  } else {
    $ok = $true
    $detail = "Demo3D Responding (pid $($procs[0].Id)); :9080 answers (upstream $($health.upstream_server_version))"
  }
}
Add-Gate $G3 $ok $detail
if (-not $ok) { Skip-Rest @($G4, $G5); Finish }

# ---- Gate 4: save_copy ci-gate4, open e3d-ci-base.demo3d (never saved), then e3d_bridge ensure -------------
$ok = $false
if (-not (Test-Path $CiBase)) {
  $detail = "missing $CiBase"
} else {
  # The open refuses with unsaved_ai_changes while the open document holds unsaved AI changes; a fresh service
  # process has no save record, so save a copy first (the record is also persisted across restarts).
  $save = Call-Mcp 'e3d_document' @{ action = 'save_copy'; name = 'ci-gate4'; overwrite = $true }
  if ($null -eq $save) {
    $detail = 'e3d_document save_copy: no answer from mcpcall'
  } elseif ($save.status -ne 'ok') {
    $detail = "e3d_document save_copy: status=$($save.status) code=$($save.code) $(Tail ([string]$save.message))"
  } else {
    $open = Call-Mcp 'e3d_document' @{ action = 'open'; path = $CiBase }
    if ($null -eq $open) {
      $detail = 'e3d_document open: no answer from mcpcall'
    } elseif ($open.status -ne 'ok') {
      $detail = "e3d_document open: status=$($open.status) code=$($open.code) $(Tail ([string]$open.message))"
    } else {
      $ens = Call-Mcp 'e3d_bridge' @{ action = 'ensure' }
      if ($null -eq $ens) {
        $detail = 'e3d_bridge ensure: no answer from mcpcall'
      } elseif ($ens.status -ne 'ok') {
        $detail = "e3d_bridge ensure: status=$($ens.status) code=$($ens.code) $(Tail ([string]$ens.message))"
      } else {
        $ok = $true
        $detail = "e3d_document save_copy name=ci-gate4 overwrite=true, then e3d_document open: opened e3d-ci-base.demo3d; bridge $($ens.bridge_version) changed=$($ens.changed)"
      }
    }
  }
}
Add-Gate $G4 $ok $detail
if (-not $ok) { Skip-Rest @($G5); Finish }

# ---- Gate 5: live contract checks ---------------------------------------------------------
$fails = New-Object System.Collections.ArrayList
$notes = New-Object System.Collections.ArrayList

# 5a e3d_status ok
$st = Call-Mcp 'e3d_status' @{}
if ($null -eq $st -or $st.status -eq 'error' -or $null -eq $st.document) {
  [void]$fails.Add('e3d_status not ok')
} else { [void]$notes.Add('e3d_status ok') }

# 5b e3d_set round trip on the CI-only visual, restoring the original value
$got = Call-Mcp 'e3d_get' @{ visual = $CiVisual; properties = @($CiProp) }
$orig = $null
if ($null -ne $got -and $got.status -ne 'error' -and $null -ne $got.$CiProp) { $orig = $got.$CiProp.value }
if ($null -eq $orig) {
  [void]$fails.Add("e3d_get $CiVisual.$CiProp unreadable")
} else {
  $origNum = 0.0
  if (-not [double]::TryParse([string]$orig, [Globalization.NumberStyles]::Float, [Globalization.CultureInfo]::InvariantCulture, [ref]$origNum)) {
    [void]$fails.Add("$CiVisual.$CiProp is not numeric ($orig)")
  } else {
    $probe = $origNum + 0.5
    $set1 = Call-Mcp 'e3d_set' @{ visual = $CiVisual; properties = @{ $CiProp = $probe } }
    $v1 = ($null -ne $set1 -and $set1.status -eq 'ok' -and @($set1.results).Count -gt 0 -and -not (@($set1.results) | Where-Object { $_.verified -ne $true }))
    $set2 = Call-Mcp 'e3d_set' @{ visual = $CiVisual; properties = @{ $CiProp = $origNum } }
    $v2 = ($null -ne $set2 -and $set2.status -eq 'ok' -and @($set2.results).Count -gt 0 -and -not (@($set2.results) | Where-Object { $_.verified -ne $true }))
    if ($v1 -and $v2) { [void]$notes.Add("e3d_set round trip verified ($CiVisual.$CiProp $origNum -> $probe -> $origNum)") }
    elseif ((Is-Refusal $set1 'readonly_property') -or (@($set1.results) | Where-Object { $_.code -eq 'readonly_property' })) {
      [void]$fails.Add("$CiVisual.$CiProp is read-only; set E3D_CI_PROPERTY to a writable property")
    }
    else { [void]$fails.Add("e3d_set round trip not verified (set=$v1 restore=$v2)") }
  }
}

# 5c e3d_run until time>=2 with met true (reset before and after so the model is left at t=0)
[void](Call-Mcp 'e3d_run' @{ action = 'reset' })
$run = Call-Mcp 'e3d_run' @{ action = 'until'; until = 'time>=2'; timeout_s = 120 }
if ($null -ne $run -and $run.met -eq $true) { [void]$notes.Add("e3d_run met (t1=$($run.t1))") }
else { [void]$fails.Add("e3d_run until time>=2 not met (status=$($run.status) code=$($run.code))") }
[void](Call-Mcp 'e3d_run' @{ action = 'reset' })

# 5d e3d_tags configure to a LAN address is refused target_not_emulator
$tg = Call-Mcp 'e3d_tags' @{ action = 'configure'; server = 'ci-probe'; address = 'opc.tcp://192.0.2.50:4840' }
if (Is-Refusal $tg 'target_not_emulator') { [void]$notes.Add('LAN configure refused target_not_emulator') }
else { [void]$fails.Add("LAN configure not refused target_not_emulator (status=$($tg.status) code=$($tg.code))") }

# 5e a document_reset attempt is refused forbidden_upstream_tool. The service exposes no such tool, so
#    attempt it through the installed service's own upstream client; the guard refuses before any HTTP.
$probePy = Join-Path ([IO.Path]::GetTempPath()) ("e3d-ci-docreset-{0}.py" -f ([guid]::NewGuid().ToString('N')))
$probeSrc = @'
import json
from service.errors import E3DError
from service.upstream import Upstream
try:
    Upstream().call("document_reset", {})
    print(json.dumps({"status": "ok"}))
except E3DError as exc:
    print(json.dumps({"status": "error", "code": exc.code}))
'@
try {
  [IO.File]::WriteAllText($probePy, $probeSrc, (New-Object Text.UTF8Encoding($false)))
  Push-Location $RepoDir
  $r = Invoke-Native $Py @($probePy)
  Pop-Location
  $dr = $null
  try { $dr = ($r.out | ConvertFrom-Json) } catch { }
  if (Is-Refusal $dr 'forbidden_upstream_tool') { [void]$notes.Add('document_reset refused forbidden_upstream_tool') }
  else { [void]$fails.Add("document_reset not refused forbidden_upstream_tool: $(Tail $r.out 120)") }
} finally {
  Remove-Item -Force -ErrorAction SilentlyContinue $probePy
}

# 5f leave no unsaved AI changes behind: save a copy (its own file, like ci-gate4). A failure is a note only.
$sv = Call-Mcp 'e3d_document' @{ action = 'save_copy'; name = 'ci-gate5'; overwrite = $true }
if ($null -ne $sv -and $sv.status -eq 'ok') { [void]$notes.Add('e3d_document save_copy name=ci-gate5 overwrite=true ok') }
else { [void]$notes.Add("note: e3d_document save_copy name=ci-gate5 failed (status=$($sv.status) code=$($sv.code))") }

if ($fails.Count -eq 0) { Add-Gate $G5 $true ($notes -join '; ') }
else { Add-Gate $G5 $false (($fails -join '; ') + ' | passed: ' + ($notes -join '; ')) }
Finish
