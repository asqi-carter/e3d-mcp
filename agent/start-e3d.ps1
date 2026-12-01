<#
.SYNOPSIS
  Starts Emulate3D with a document, starts its MCP web server on :9080 and makes the e3d-mcp bridge ready.
.DESCRIPTION
  Run after agent\install-e3d-mcp.ps1 and before the ci validation. It must run in the interactive desktop
  session of the logged-in user (not over plain ssh in session 0): it drives the Demo3D UI.
  UI Automation, SendKeys and a keyboard-only foreground call (an Alt key tap, then SetForegroundWindow) are used
  (InvokePattern and friends for the UI). Mouse injection is dead on that desktop, so no mouse is driven.

  Steps (one output line each; the last line is RESULT_JSON:{"steps":[{name,ok,detail}],"ok":..}):
    already_running  exit 2 when a Demo3D process exists, unless -RestartServer
    launch           Demo3D.exe "<doc>" from the Emulate3D 2026 install folder
    dialogs          'Select Edition (2026)' (pick -Edition, then OK) and 'Disclaimer' (Accept)
    immediate_window Use an already-open Immediate Window input (a textEdit wider than 600 px) if there is one;
                     else Invoke the 'Immediate Window' button and pick the widest textEdit that was not there before.
                     The step detail says which way it went.
    server_start     Bring the Demo3D main window to the foreground (Alt tap + SetForegroundWindow, checked with
                     GetForegroundWindow, up to 3 tries, else exit 4), focus the input (HasKeyboardFocus is checked),
                     SendKeys App.WebConfiguration.StartServerAsync() (RestartServerAsync with -RestartServer),
                     confirm the method name is echoed in the output pane (textOutput) or the 'Warning' dialog shows,
                     else repeat foreground, focus and send once; then Invoke 'Accept' in the 'Warning' dialog.
                     The step detail says 'landed on attempt N'.
    port             wait for TCP 9080 on 127.0.0.1
    bridge           e3d-mcp e3d_bridge ensure, then e3d_status, over MCP HTTP on 127.0.0.1:8786.
                     Success detail ends with created=<json map project->host> and restart=<scripted_test|manual|empty>;
                     an error detail ends with state=<json> (the error's state object).

  Exit codes: 0 ok, 1 usage, 2 already running, 3 launch or dialogs, 4 immediate window or Demo3D not in the foreground, 5 port, 6 bridge.
  With -RestartServer and a running Demo3D, launch and dialogs are skipped and the running instance is used.
  Set E3D_INSTALL_DIR to override the Emulate3D install folder search.
  Status: pending bench verification on the Emulate3D box. The UI Automation names are taken from the PRD
  and have not been checked against the live application.
.PARAMETER Document
  File name inside <Desktop>\e3ddemos (the .demo3d extension is added when missing).
.PARAMETER Edition
  Edition to pick in 'Select Edition (2026)'.
.PARAMETER RestartServer
  Restart the already running web server (RestartServerAsync) instead of starting it.
.PARAMETER TimeoutSec
  Budget for the launch dialogs and for the :9080 wait.
#>
[CmdletBinding()]
param(
  [string]$Document,
  [string]$Edition = 'Emulate3D Ultimate',
  [switch]$RestartServer,
  [int]$TimeoutSec = 300
)
$ErrorActionPreference = 'Stop'

$EXIT_OK        = 0
$EXIT_USAGE     = 1
$EXIT_RUNNING   = 2
$EXIT_LAUNCH    = 3
$EXIT_IMMEDIATE = 4
$EXIT_PORT      = 5
$EXIT_BRIDGE    = 6

$McpUrl   = 'http://127.0.0.1:8786/mcp'
$WebPort  = 9080
$Steps    = New-Object System.Collections.ArrayList

function Add-Step([string]$Name, [bool]$Ok, [string]$Detail) {
  [void]$Steps.Add([ordered]@{ name = $Name; ok = $Ok; detail = $Detail })
  Write-Host ("step {0}: {1} - {2}" -f $Name, $(if ($Ok) { 'ok' } else { 'FAIL' }), $Detail)
}

function Finish([int]$Code) {
  $allOk = ($Code -eq $EXIT_OK)
  foreach ($s in $Steps) { if (-not $s.ok) { $allOk = $false } }
  $result = [ordered]@{ steps = @($Steps); ok = $allOk }
  Write-Host ('RESULT_JSON:' + ($result | ConvertTo-Json -Depth 6 -Compress))
  exit $Code
}

function Stop-With([int]$Code, [string]$Name, [string]$Detail) {
  Add-Step $Name $false $Detail
  Finish $Code
}

# ---- usage checks -----------------------------------------------------------------------------------------------
if (-not $Document) { [Console]::Error.WriteLine('start-e3d: -Document is required'); exit $EXIT_USAGE }
if ($TimeoutSec -lt 10) { [Console]::Error.WriteLine('start-e3d: -TimeoutSec must be at least 10'); exit $EXIT_USAGE }
if ((Get-Process -Id $PID).SessionId -eq 0) {
  [Console]::Error.WriteLine('start-e3d: must run in the interactive desktop session (this is session 0)')
  exit $EXIT_USAGE
}
$Desktop = [Environment]::GetFolderPath('Desktop')
$DocDir  = Join-Path $Desktop 'e3ddemos'
$DocPath = Join-Path $DocDir $Document
if (-not (Test-Path $DocPath -PathType Leaf) -and (Test-Path "$DocPath.demo3d" -PathType Leaf)) { $DocPath = "$DocPath.demo3d" }
if (-not (Test-Path $DocPath -PathType Leaf)) {
  [Console]::Error.WriteLine("start-e3d: document not found: $DocPath")
  exit $EXIT_USAGE
}

Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -AssemblyName System.Windows.Forms
# Keyboard-only foreground helper: no mouse functions are declared.
Add-Type -Namespace E3d -Name Win32 -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
[DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
[DllImport("user32.dll")] public static extern void keybd_event(byte bVk, byte bScan, uint dwFlags, UIntPtr dwExtraInfo);
'@

# ---- UI Automation helpers ---------------------------------------------------------------------------------------
function Get-DemoPids {
  return @(Get-Process -Name 'Demo3D' -ErrorAction SilentlyContinue | ForEach-Object { $_.Id })
}

function Get-DemoWindows {
  # Top-level windows owned by a Demo3D process (main window and dialogs).
  $root = [Windows.Automation.AutomationElement]::RootElement
  $out = @()
  foreach ($p in (Get-DemoPids)) {
    $cond = New-Object Windows.Automation.PropertyCondition ([Windows.Automation.AutomationElement]::ProcessIdProperty), $p
    foreach ($w in $root.FindAll([Windows.Automation.TreeScope]::Children, $cond)) { $out += $w }
  }
  return $out
}

function Find-Window([string]$Name) {
  # The Warning and Disclaimer dialogs open as child Window elements of the main window, so look at the
  # top-level windows first and then at each one's direct child windows.
  $windowType = New-Object Windows.Automation.PropertyCondition ([Windows.Automation.AutomationElement]::ControlTypeProperty), ([Windows.Automation.ControlType]::Window)
  $tops = @(Get-DemoWindows)
  foreach ($w in $tops) { if ($w.Current.Name -eq $Name) { return $w } }
  foreach ($w in $tops) {
    foreach ($c in $w.FindAll([Windows.Automation.TreeScope]::Children, $windowType)) {
      if ($c.Current.Name -eq $Name) { return $c }
    }
  }
  return $null
}

function Find-ByName($Scope, [string]$Name) {
  $cond = New-Object Windows.Automation.PropertyCondition ([Windows.Automation.AutomationElement]::NameProperty), $Name
  return $Scope.FindFirst([Windows.Automation.TreeScope]::Descendants, $cond)
}

function Invoke-Element($Element) {
  # UI Automation Invoke; falls back to selecting the element when it only supports SelectionItem.
  $pattern = $null
  if ($Element.TryGetCurrentPattern([Windows.Automation.InvokePattern]::Pattern, [ref]$pattern)) {
    ([Windows.Automation.InvokePattern]$pattern).Invoke()
    return $true
  }
  if ($Element.TryGetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern, [ref]$pattern)) {
    ([Windows.Automation.SelectionItemPattern]$pattern).Select()
    return $true
  }
  return $false
}

function Invoke-ButtonByName($Scope, [string]$Name) {
  $el = Find-ByName $Scope $Name
  if ($null -eq $el) { return $false }
  return (Invoke-Element $el)
}

function Select-EditionItem($Dialog, [string]$EditionName) {
  # The edition may be a list item, a radio button or an item of a combo box (expand it first).
  $el = Find-ByName $Dialog $EditionName
  if ($null -eq $el) {
    $combo = $Dialog.FindFirst([Windows.Automation.TreeScope]::Descendants,
      (New-Object Windows.Automation.PropertyCondition ([Windows.Automation.AutomationElement]::ControlTypeProperty), ([Windows.Automation.ControlType]::ComboBox)))
    if ($null -ne $combo) {
      $ec = $null
      if ($combo.TryGetCurrentPattern([Windows.Automation.ExpandCollapsePattern]::Pattern, [ref]$ec)) {
        ([Windows.Automation.ExpandCollapsePattern]$ec).Expand()
        Start-Sleep -Milliseconds 500
        $el = Find-ByName $Dialog $EditionName
        if ($null -eq $el) { $el = Find-ByName ([Windows.Automation.AutomationElement]::RootElement) $EditionName }
      }
    }
  }
  if ($null -eq $el) { return $false }
  return (Invoke-Element $el)
}

function Get-TextEdits($Scope) {
  $cond = New-Object Windows.Automation.PropertyCondition ([Windows.Automation.AutomationElement]::AutomationIdProperty), 'textEdit'
  return @($Scope.FindAll([Windows.Automation.TreeScope]::Descendants, $cond))
}

function Get-RuntimeKey($Element) { return ($Element.GetRuntimeId() -join '.') }

function Find-ImmediateButtonOnce {
  foreach ($w in (Get-DemoWindows)) {
    $b = Find-ByName $w 'Immediate Window'
    if ($null -ne $b) { return $b }
  }
  return $null
}

function Select-RibbonTab([string]$TabName) {
  # Select a ribbon tab through SelectionItemPattern; the tab's content is only realized once it is selected.
  foreach ($w in (Get-DemoWindows)) {
    $tab = Find-ByName $w $TabName
    if ($null -eq $tab) { continue }
    $pattern = $null
    if ($tab.TryGetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern, [ref]$pattern)) {
      ([Windows.Automation.SelectionItemPattern]$pattern).Select()
      return $true
    }
  }
  return $false
}

function Find-ImmediateButton {
  $b = Find-ImmediateButtonOnce
  if ($null -ne $b) { return $b }
  # Ribbon not realized yet: select another tab (the live names: Arrange, Visualization), then Home, and search again.
  foreach ($other in @('Arrange', 'Visualization')) {
    if (Select-RibbonTab $other) { break }
  }
  Start-Sleep -Milliseconds 300
  [void](Select-RibbonTab 'Home')
  Start-Sleep -Milliseconds 500
  return (Find-ImmediateButtonOnce)
}

function Get-DemoMainHandle {
  foreach ($p in (Get-DemoPids)) {
    $proc = Get-Process -Id $p -ErrorAction SilentlyContinue
    if ($null -ne $proc -and $proc.MainWindowHandle -ne [IntPtr]::Zero) { return $proc.MainWindowHandle }
  }
  return [IntPtr]::Zero
}

function Set-DemoForeground {
  # Alt key tap (keybd_event 0x12 down, up) lifts the foreground lock, then SetForegroundWindow(MainWindowHandle).
  # Verified with GetForegroundWindow; up to three tries. Keyboard only, no mouse.
  for ($i = 1; $i -le 3; $i++) {
    $h = Get-DemoMainHandle
    if ($h -ne [IntPtr]::Zero) {
      [E3d.Win32]::keybd_event(0x12, 0, 0, [UIntPtr]::Zero)
      [E3d.Win32]::keybd_event(0x12, 0, 2, [UIntPtr]::Zero)
      [void][E3d.Win32]::SetForegroundWindow($h)
      Start-Sleep -Milliseconds 300
      if ([E3d.Win32]::GetForegroundWindow() -eq $h) { return $true }
    }
    Start-Sleep -Milliseconds 500
  }
  return $false
}

function Get-OutputText {
  # Text of the output pane (AutomationId textOutput) through TextPattern; '' when it cannot be read.
  $cond = New-Object Windows.Automation.PropertyCondition ([Windows.Automation.AutomationElement]::AutomationIdProperty), 'textOutput'
  foreach ($w in (Get-DemoWindows)) {
    $el = $w.FindFirst([Windows.Automation.TreeScope]::Descendants, $cond)
    if ($null -eq $el) { continue }
    $pattern = $null
    if ($el.TryGetCurrentPattern([Windows.Automation.TextPattern]::Pattern, [ref]$pattern)) {
      return [string]([Windows.Automation.TextPattern]$pattern).DocumentRange.GetText(-1)
    }
  }
  return ''
}

function Get-MatchCount([string]$Text, [string]$Needle) {
  if (-not $Text) { return 0 }
  return ([regex]::Matches($Text, [regex]::Escape($Needle))).Count
}

# ---- MCP HTTP client (streamable HTTP; same protocol as ci\mcpcall.py) ---------------------------------------------
function Read-McpBody($Response) {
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

function New-McpSession([string]$Url, [int]$HttpTimeoutSec) {
  $proto = '2025-06-18'
  $headers = @{ Accept = 'application/json, text/event-stream' }
  if ($env:E3D_TOKEN) { $headers['Authorization'] = "Bearer $($env:E3D_TOKEN)" }
  $session = @{ url = $Url; headers = $headers; timeout = $HttpTimeoutSec; next = 1 }
  $init = @{ jsonrpc = '2.0'; id = 1; method = 'initialize'; params = @{ protocolVersion = $proto; capabilities = @{}; clientInfo = @{ name = 'start-e3d'; version = '0' } } }
  $r = Send-Mcp $session $init
  $sid = [string]@($r.Headers['Mcp-Session-Id'])[0]
  if ($sid) { $headers['Mcp-Session-Id'] = $sid; $headers['MCP-Protocol-Version'] = $proto }
  [void](Send-Mcp $session @{ jsonrpc = '2.0'; method = 'notifications/initialized' })
  return $session
}

function Send-Mcp($Session, $Payload) {
  $bytes = [Text.Encoding]::UTF8.GetBytes(($Payload | ConvertTo-Json -Depth 8 -Compress))
  return (Invoke-WebRequest -Uri $Session.url -Method Post -Body $bytes -ContentType 'application/json' `
            -Headers $Session.headers -UseBasicParsing -TimeoutSec $Session.timeout)
}

function Invoke-McpTool($Session, [string]$Tool, $ToolArgs) {
  # Returns the tool result object; throws when the endpoint does not answer.
  $Session.next = $Session.next + 1
  $id = $Session.next
  $r = Send-Mcp $Session @{ jsonrpc = '2.0'; id = $id; method = 'tools/call'; params = @{ name = $Tool; arguments = $ToolArgs } }
  foreach ($m in (Read-McpBody $r)) {
    if ($m.id -eq $id) {
      if ($m.error) { throw "tools/call $Tool failed: $($m.error | ConvertTo-Json -Compress)" }
      if ($m.result.structuredContent) { return $m.result.structuredContent }
      $txt = (@($m.result.content) | Where-Object { $_.type -eq 'text' } | ForEach-Object { $_.text }) -join ''
      try { return ($txt | ConvertFrom-Json) } catch { return @{ text = $txt } }
    }
  }
  throw "no response to $Tool"
}

function Test-Port([int]$TcpPort) {
  $tcp = New-Object Net.Sockets.TcpClient
  try {
    $iar = $tcp.BeginConnect('127.0.0.1', $TcpPort, $null, $null)
    return ($iar.AsyncWaitHandle.WaitOne(1000) -and $tcp.Connected)
  } catch { return $false } finally { $tcp.Close() }
}

function Find-DemoExe {
  $roots = @()
  if ($env:E3D_INSTALL_DIR) { $roots += $env:E3D_INSTALL_DIR }
  foreach ($pf in @($env:ProgramFiles, ${env:ProgramFiles(x86)})) {
    if (-not $pf) { continue }
    foreach ($base in @($pf, (Join-Path $pf 'Rockwell Automation'))) {
      if (Test-Path $base) {
        $roots += @(Get-ChildItem -Path $base -Directory -Filter 'Emulate3D*' -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName })
      }
    }
  }
  $found = @()
  foreach ($r in $roots) {
    if (Test-Path (Join-Path $r 'Demo3D.exe')) { $found += (Join-Path $r 'Demo3D.exe'); continue }
    $found += @(Get-ChildItem -Path $r -Filter 'Demo3D.exe' -Recurse -Depth 2 -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName })
  }
  if ($found.Count -eq 0) { return $null }
  $pref = @($found | Where-Object { $_ -match '2026' })
  if ($pref.Count -gt 0) { return $pref[0] }
  return $found[0]
}

# ---- 1. already_running -------------------------------------------------------------------------------------------
$running = @(Get-DemoPids)
if ($running.Count -gt 0 -and -not $RestartServer) {
  Stop-With $EXIT_RUNNING 'already_running' ("Demo3D is already running (pid {0}); use -RestartServer to restart its web server" -f ($running -join ','))
}
if ($running.Count -gt 0) { Add-Step 'already_running' $true ("Demo3D running (pid {0}); -RestartServer given, reusing it" -f ($running -join ',')) }
else { Add-Step 'already_running' $true 'no Demo3D process' }

$reuse = ($running.Count -gt 0)

# ---- 2. launch ----------------------------------------------------------------------------------------------------
if ($reuse) {
  Add-Step 'launch' $true 'skipped: reusing the running Demo3D'
} else {
  $exe = Find-DemoExe
  if (-not $exe) { Stop-With $EXIT_LAUNCH 'launch' 'Demo3D.exe not found under an Emulate3D install folder (set E3D_INSTALL_DIR)' }
  try {
    Start-Process -FilePath $exe -ArgumentList ('"{0}"' -f $DocPath) -WorkingDirectory (Split-Path -Parent $exe) | Out-Null
  } catch {
    Stop-With $EXIT_LAUNCH 'launch' "could not start ${exe}: $($_.Exception.Message)"
  }
  $deadline = (Get-Date).AddSeconds(30)
  while ((Get-Date) -lt $deadline -and (Get-DemoPids).Count -eq 0) { Start-Sleep -Milliseconds 500 }
  if ((Get-DemoPids).Count -eq 0) { Stop-With $EXIT_LAUNCH 'launch' "Demo3D process did not appear after starting $exe" }
  Add-Step 'launch' $true ("started $exe with $DocPath")
}

# ---- 3. dialogs ---------------------------------------------------------------------------------------------------
if ($reuse) {
  Add-Step 'dialogs' $true 'skipped: reusing the running Demo3D'
} else {
  $deadline = (Get-Date).AddSeconds($TimeoutSec)
  $edDone = $false
  $disDone = $false
  $lastAction = Get-Date
  $err = $null
  while ((Get-Date) -lt $deadline) {
    try {
      $ed = Find-Window 'Select Edition (2026)'
      if ($null -ne $ed) {
        if (-not (Select-EditionItem $ed $Edition)) { $err = "edition '$Edition' not found in 'Select Edition (2026)'"; break }
        Start-Sleep -Milliseconds 300
        if (-not (Invoke-ButtonByName $ed 'OK')) { $err = "no OK button in 'Select Edition (2026)'"; break }
        $edDone = $true
        $lastAction = Get-Date
        Start-Sleep -Seconds 1
        continue
      }
      $dis = Find-Window 'Disclaimer'
      if ($null -ne $dis) {
        if (-not (Invoke-ButtonByName $dis 'Accept')) { $err = "no Accept button in 'Disclaimer'"; break }
        $disDone = $true
        $lastAction = Get-Date
        Start-Sleep -Seconds 1
        break
      }
      # No dialog showing: done once the main window offers the Immediate Window button and nothing happened for 3 s.
      if (((Get-Date) - $lastAction).TotalSeconds -ge 3 -and $null -ne (Find-ImmediateButton)) { break }
    } catch {
      $err = "UI Automation error: $($_.Exception.Message)"
      break
    }
    Start-Sleep -Seconds 1
  }
  if ($err) { Stop-With $EXIT_LAUNCH 'dialogs' $err }
  if (-not $disDone -and $null -eq (Find-ImmediateButton)) {
    Stop-With $EXIT_LAUNCH 'dialogs' "dialogs not completed within $TimeoutSec s (edition answered: $edDone, disclaimer answered: $disDone)"
  }
  Add-Step 'dialogs' $true ("edition answered: $edDone; disclaimer answered: $disDone")
}

# ---- 4. immediate_window ---------------------------------------------------------------------------------------------
$edit = $null
$ImmediateMinWidth = 600   # the Catalogs search box is a textEdit too, but narrower than this
try {
  # First look for an Immediate Window that is already open: invoking the button again would toggle it away.
  $open = @()
  foreach ($w in (Get-DemoWindows)) {
    foreach ($e in (Get-TextEdits $w)) { if ($e.Current.BoundingRectangle.Width -gt $ImmediateMinWidth) { $open += $e } }
  }
  if ($open.Count -gt 0) {
    $edit = ($open | Sort-Object { $_.Current.BoundingRectangle.Width } -Descending)[0]
    Add-Step 'immediate_window' $true ("already open, button not invoked; textEdit width {0}" -f [int]$edit.Current.BoundingRectangle.Width)
  } else {
    $deadline = (Get-Date).AddSeconds([Math]::Min($TimeoutSec, 120))
    $button = $null
    while ((Get-Date) -lt $deadline -and $null -eq $button) {
      $button = Find-ImmediateButton
      if ($null -eq $button) { Start-Sleep -Seconds 1 }
    }
    if ($null -eq $button) { Stop-With $EXIT_IMMEDIATE 'immediate_window' "button 'Immediate Window' not found" }
    # The Catalogs search box has the same AutomationId, so remember what was there before the invoke.
    $before = @{}
    foreach ($w in (Get-DemoWindows)) { foreach ($e in (Get-TextEdits $w)) { $before[(Get-RuntimeKey $e)] = $true } }
    if (-not (Invoke-Element $button)) { Stop-With $EXIT_IMMEDIATE 'immediate_window' "'Immediate Window' button does not support Invoke" }
    $deadline = (Get-Date).AddSeconds(20)
    while ((Get-Date) -lt $deadline -and $null -eq $edit) {
      Start-Sleep -Milliseconds 500
      $new = @()
      foreach ($w in (Get-DemoWindows)) {
        foreach ($e in (Get-TextEdits $w)) { if (-not $before.ContainsKey((Get-RuntimeKey $e))) { $new += $e } }
      }
      if ($new.Count -gt 0) { $edit = ($new | Sort-Object { $_.Current.BoundingRectangle.Width } -Descending)[0] }
    }
    if ($null -eq $edit) { Stop-With $EXIT_IMMEDIATE 'immediate_window' 'no new textEdit appeared after invoking Immediate Window' }
    Add-Step 'immediate_window' $true ("opened via button; textEdit width {0}" -f [int]$edit.Current.BoundingRectangle.Width)
  }
} catch {
  Stop-With $EXIT_IMMEDIATE 'immediate_window' "UI Automation error: $($_.Exception.Message)"
}

# ---- 5. server_start ---------------------------------------------------------------------------------------------------
try {
  $method = if ($RestartServer) { 'RestartServerAsync' } else { 'StartServerAsync' }
  $warn = $null
  $echoed = $false
  $landed = 0
  for ($attempt = 1; $attempt -le 2 -and $landed -eq 0; $attempt++) {
    if (-not (Set-DemoForeground)) { Stop-With $EXIT_IMMEDIATE 'server_start' 'Demo3D is not the foreground window; keys would go elsewhere' }
    $edit.SetFocus()
    Start-Sleep -Milliseconds 500
    if (-not $edit.Current.HasKeyboardFocus) {
      if (-not (Set-DemoForeground)) { Stop-With $EXIT_IMMEDIATE 'server_start' 'Demo3D is not the foreground window; keys would go elsewhere' }
      $edit.SetFocus()
      Start-Sleep -Milliseconds 500
    }
    $before = Get-MatchCount (Get-OutputText) $method
    # In SendKeys, ( and ) are special; {(} and {)} send them literally.
    [System.Windows.Forms.SendKeys]::SendWait("App.WebConfiguration.$method{(}{)}{ENTER}")
    $warn = $null
    $echoed = $false
    $deadline = (Get-Date).AddSeconds(15)
    while ((Get-Date) -lt $deadline -and $null -eq $warn) {
      Start-Sleep -Milliseconds 500
      $warn = Find-Window 'Warning'
      if (-not $echoed -and (Get-MatchCount (Get-OutputText) $method) -gt $before) { $echoed = $true }
    }
    if ($null -ne $warn -or $echoed) { $landed = $attempt }
  }
  if ($null -ne $warn) {
    if (-not (Invoke-ButtonByName $warn 'Accept')) { Stop-With $EXIT_PORT 'server_start' "no Accept button in the 'Warning' dialog" }
    Add-Step 'server_start' $true "sent $method(); landed on attempt $landed; accepted the Warning dialog"
  } elseif ($landed -gt 0) {
    Add-Step 'server_start' $true "sent $method(); landed on attempt $landed; echoed in the output pane, no Warning dialog appeared"
  } else {
    Add-Step 'server_start' $true "sent $method(); neither an echo nor the Warning dialog appeared after 2 attempts; continuing to the port step"
  }
} catch {
  Stop-With $EXIT_PORT 'server_start' "SendKeys/UI Automation error: $($_.Exception.Message)"
}

# ---- 6. port ----------------------------------------------------------------------------------------------------------------
$deadline = (Get-Date).AddSeconds($TimeoutSec)
$open = $false
while ((Get-Date) -lt $deadline) {
  if (Test-Port $WebPort) { $open = $true; break }
  Start-Sleep -Seconds 1
}
if (-not $open) { Stop-With $EXIT_PORT 'port' "nothing listens on 127.0.0.1:$WebPort after $TimeoutSec s" }
Add-Step 'port' $true "127.0.0.1:$WebPort accepts connections"

# ---- 7. bridge ----------------------------------------------------------------------------------------------------------------
try {
  $session = New-McpSession $McpUrl 300
  $ens = Invoke-McpTool $session 'e3d_bridge' @{ action = 'ensure' }
  if ($ens.status -ne 'ok') {
    $state = if ($null -ne $ens.state) { ($ens.state | ConvertTo-Json -Depth 6 -Compress) } else { 'null' }
    Stop-With $EXIT_BRIDGE 'bridge' "e3d_bridge ensure: status=$($ens.status) code=$($ens.code) $($ens.message) state=$state"
  }
  $st = Invoke-McpTool $session 'e3d_status' @{}
  if ($st.status -eq 'error') {
    Stop-With $EXIT_BRIDGE 'bridge' "e3d_status: code=$($st.code) $($st.message)"
  }
  $created = if ($null -ne $ens.created) { ($ens.created | ConvertTo-Json -Depth 4 -Compress) } else { '{}' }
  Add-Step 'bridge' $true "ensure ok (bridge $($ens.bridge_version), changed=$($ens.changed)) created=$created restart=$($ens.restart); e3d_status ok"
} catch {
  Stop-With $EXIT_BRIDGE 'bridge' "e3d-mcp at ${McpUrl}: $($_.Exception.Message)"
}

Finish $EXIT_OK
