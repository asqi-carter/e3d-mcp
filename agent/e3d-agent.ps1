<#
.SYNOPSIS
  Reusable claude driver for the e3d-mcp service on the Emulate3D host (see agent/README.md).
.DESCRIPTION
  Runs `claude` headless against the e3d-mcp MCP server (http://127.0.0.1:8786/mcp) and keeps the
  session between calls so a long job can be driven in several steps.

  * The prompt goes to claude on STDIN. It is never placed on the argv, because argv truncates at
    embedded quotes.
  * State lives in ~\.e3d-agent\ : <project>.sid, <project>.sid.history, <project>.lock
    ({pid, started_at, sid}; a lock whose pid is dead is taken over) and <project>.stream.jsonl.
  * The timeout is a watchdog timer (System.Timers.Timer). It kills claude even when claude prints
    nothing, and a timeout always exits 3.

  Exit codes:
    0  ok
    1  usage error or failed preflight
    2  lock held by a live agent run
    3  timeout (watchdog killed claude)
    4  accounting failure (-Batch)
.PARAMETER Prompt        Prompt text.
.PARAMETER PromptFile    File holding the prompt (UTF-8).
.PARAMETER Project       State name; separate projects keep separate sessions. Default: e3d.
.PARAMETER New           Start a fresh session (the old sid moves to .sid.history).
.PARAMETER TimeoutSec    Watchdog limit in seconds. Default 1800.
.PARAMETER Check         Run the preflight and exit (0 pass, 1 fail).
.PARAMETER Echo          Add mcp__logix-mcp and the echoctl Bash allow-patterns; -Check also runs echoctl --status.
.PARAMETER Batch         The prompt must hold `ITEM <id>:` lines; the reply must answer each and end with an ACCOUNTING: block.
.PARAMETER Tail          Print the last N stream events of the project and exit.
.PARAMETER Transcript    Also write the assistant text to this file.
.PARAMETER Model         Pinned model id. Default claude-opus-5-5.
.PARAMETER Tools         Space separated allowed tools. Default 'mcp__e3d-mcp Read Grep Glob'.
#>
[CmdletBinding()]
param(
  [string]$Prompt,
  [string]$PromptFile,
  [string]$Project = 'e3d',
  [switch]$New,
  [int]$TimeoutSec = 1800,
  [switch]$Check,
  [switch]$Echo,
  [switch]$Batch,
  [int]$Tail = 0,
  [string]$Transcript,
  [string]$Model = 'claude-opus-5-5',
  [string]$Tools = 'mcp__e3d-mcp Read Grep Glob',
  [string]$McpConfig,
  [string]$StateDir,
  [string]$McpUrl = 'http://127.0.0.1:8786/mcp',
  [string]$ClaudeExe = 'claude'
)

$ErrorActionPreference = 'Stop'

# ---- Exit-code table (keep in sync with the README) -------------------------------------------
$EXIT_OK         = 0   # ok
$EXIT_USAGE      = 1   # usage error / preflight failed
$EXIT_LOCK       = 2   # lock held by a live run
$EXIT_TIMEOUT    = 3   # watchdog timeout (never 0)
$EXIT_ACCOUNTING = 4   # -Batch accounting failed

$EchoctlAllow = @('Bash(echoctl --status)', 'Bash(echoctl status*)', 'Bash(echoctl list*)', 'Bash(echoctl start*)', 'Bash(echoctl stop*)')

function Fail([int]$Code, [string]$Msg) {
  [Console]::Error.WriteLine("e3d-agent: $Msg")
  exit $Code
}

# ---- State paths ------------------------------------------------------------------------------
if (-not $StateDir) { $StateDir = Join-Path ([Environment]::GetFolderPath('UserProfile')) '.e3d-agent' }
if ($Project -notmatch '^[A-Za-z0-9._-]+$') { Fail $EXIT_USAGE "invalid -Project '$Project'" }
$SidFile     = Join-Path $StateDir "$Project.sid"
$HistoryFile = Join-Path $StateDir "$Project.sid.history"
$LockFile    = Join-Path $StateDir "$Project.lock"
$StreamFile  = Join-Path $StateDir "$Project.stream.jsonl"
$EffMcpFile  = Join-Path $StateDir "$Project.mcp.json"
if (-not (Test-Path $StateDir)) { [void](New-Item -ItemType Directory -Force -Path $StateDir) }

$Utf8 = New-Object System.Text.UTF8Encoding($false)

# ---- Helpers ----------------------------------------------------------------------------------
function Resolve-McpTemplate {
  if ($McpConfig) { return $McpConfig }
  $here = Split-Path -Parent $MyInvocation.ScriptName
  foreach ($c in @((Join-Path $here 'mcp.json'), (Join-Path $StateDir 'mcp.json'))) {
    if (Test-Path $c) { return $c }
  }
  return $null
}

function Get-EffectiveTools {
  $list = @($Tools -split '\s+' | Where-Object { $_ })
  if ($Echo) {
    if ($list -notcontains 'mcp__logix-mcp') { $list += 'mcp__logix-mcp' }
    foreach ($p in $EchoctlAllow) { if ($list -notcontains $p) { $list += $p } }
  }
  return $list
}

function Write-EffectiveMcpConfig {
  # Copies mcp.json with e3d-mcp always present; logix-mcp only with -Echo.
  $src = Resolve-McpTemplate
  $servers = [ordered]@{}
  if ($src) {
    $doc = Get-Content -Raw -Path $src | ConvertFrom-Json
    foreach ($p in $doc.mcpServers.PSObject.Properties) {
      if ($p.Name -eq 'logix-mcp' -and -not $Echo) { continue }
      $servers[$p.Name] = $p.Value
    }
  }
  if (-not $servers.Contains('e3d-mcp')) { $servers['e3d-mcp'] = [ordered]@{ type = 'http'; url = $McpUrl } }
  [IO.File]::WriteAllText($EffMcpFile, ([ordered]@{ mcpServers = $servers } | ConvertTo-Json -Depth 8), $Utf8)
  return $EffMcpFile
}

function Quote-Arg([string]$A) {
  if ($A -eq '') { return '""' }
  if ($A -notmatch '[\s"]') { return $A }
  return '"' + ($A -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"'
}

function Test-PidAlive([int]$ProcId) {
  if ($ProcId -le 0) { return $false }
  return [bool](Get-Process -Id $ProcId -ErrorAction SilentlyContinue)
}

function Get-Sid {
  if (Test-Path $SidFile) { return ((Get-Content -Raw -Path $SidFile).Trim()) }
  return ''
}

function Set-Sid([string]$Sid) {
  $old = Get-Sid
  if ($old -and $old -ne $Sid) { Add-Content -Path $HistoryFile -Value $old -Encoding UTF8 }
  [IO.File]::WriteAllText($SidFile, $Sid, $Utf8)
}

# ---- Minimal MCP client for -Check (streamable HTTP, JSON or SSE answers) ----------------------
function Read-McpBody($Resp) {
  $text = $Resp.Content
  if ($text -is [byte[]]) { $text = $Utf8.GetString($text) }
  $ct = [string]$Resp.Headers['Content-Type']
  if ($ct -like '*text/event-stream*') {
    $datas = @($text -split "`r?`n" | Where-Object { $_ -like 'data:*' } | ForEach-Object { $_.Substring(5).Trim() })
    if ($datas.Count -eq 0) { return $null }
    return ($datas[-1] | ConvertFrom-Json)
  }
  if (-not $text.Trim()) { return $null }
  return ($text | ConvertFrom-Json)
}

function Invoke-McpTool([string]$Tool, $ToolArgs = @{}) {
  $h = @{ Accept = 'application/json, text/event-stream' }
  $init = @{ jsonrpc = '2.0'; id = 1; method = 'initialize'; params = @{
      protocolVersion = '2025-06-18'; capabilities = @{}; clientInfo = @{ name = 'e3d-agent'; version = '1' } } }
  $r = Invoke-WebRequest -UseBasicParsing -Method Post -Uri $McpUrl -Headers $h -ContentType 'application/json' `
        -Body ($init | ConvertTo-Json -Depth 8 -Compress) -TimeoutSec 30
  $sess = $r.Headers['Mcp-Session-Id']
  if ($sess) { $h['Mcp-Session-Id'] = [string]$sess }
  try {
    [void](Invoke-WebRequest -UseBasicParsing -Method Post -Uri $McpUrl -Headers $h -ContentType 'application/json' `
        -Body '{"jsonrpc":"2.0","method":"notifications/initialized"}' -TimeoutSec 30)
  } catch { }
  $call = @{ jsonrpc = '2.0'; id = 2; method = 'tools/call'; params = @{ name = $Tool; arguments = $ToolArgs } }
  $r2 = Invoke-WebRequest -UseBasicParsing -Method Post -Uri $McpUrl -Headers $h -ContentType 'application/json' `
        -Body ($call | ConvertTo-Json -Depth 8 -Compress) -TimeoutSec 120
  $msg = Read-McpBody $r2
  if (-not $msg -or -not $msg.result) { throw "no result from $Tool" }
  if ($msg.result.structuredContent) { return $msg.result.structuredContent }
  $t = ($msg.result.content | Select-Object -First 1).text
  try { return ($t | ConvertFrom-Json) } catch { return [pscustomobject]@{ text = $t } }
}

# ---- -Check preflight --------------------------------------------------------------------------
function Invoke-Preflight {
  $results = New-Object System.Collections.ArrayList
  function Rec([string]$Name, [bool]$Ok, [string]$Detail) {
    [void]$results.Add(@{ name = $Name; ok = $Ok })
    Write-Host ('{0,-18} {1} {2}' -f $Name, $(if ($Ok) { 'ok  ' } else { 'FAIL' }), $Detail)
  }

  # 1. claude on PATH + model pin
  $cl = Get-Command $ClaudeExe -ErrorAction SilentlyContinue
  Rec 'claude_on_path' ([bool]$cl) $(if ($cl) { $cl.Source } else { "'$ClaudeExe' not found on PATH" })
  $pinned = ($Model -match '^claude-[a-z0-9]+(-[a-z0-9]+)+$')
  Rec 'model_pin' $pinned $(if ($pinned) { $Model } else { "'$Model' is not a pinned model id (aliases like 'opus' drift)" })

  # 2. e3d-mcp e3d_health
  $healthOk = $false
  try {
    $h = Invoke-McpTool 'e3d_health'
    $healthOk = [bool]$h
    Rec 'e3d_health' $healthOk (($h | ConvertTo-Json -Depth 4 -Compress))
  } catch { Rec 'e3d_health' $false $_.Exception.Message }

  # 3. Demo3D Responding
  $d = @(Get-Process -Name 'Demo3D' -ErrorAction SilentlyContinue)
  $resp = ($d.Count -gt 0 -and -not ($d | Where-Object { -not $_.Responding }))
  Rec 'demo3d_responding' $resp $(if ($d.Count -eq 0) { 'Demo3D process not running' } elseif ($resp) { "pid $($d[0].Id)" } else { 'not responding' })

  # 4. bridge status
  try {
    $b = Invoke-McpTool 'e3d_bridge' @{ action = 'status' }
    $bok = -not ($b.PSObject.Properties.Name -contains 'error') -and -not ($b.PSObject.Properties.Name -contains 'code')
    Rec 'bridge_status' $bok (($b | ConvertTo-Json -Depth 4 -Compress))
  } catch { Rec 'bridge_status' $false $_.Exception.Message }

  # 5. Echo
  if ($Echo) {
    $ec = Get-Command 'echoctl' -ErrorAction SilentlyContinue
    if (-not $ec) { Rec 'echoctl_status' $false 'echoctl not found on PATH' }
    else {
      $out = (& echoctl --status 2>&1 | Out-String).Trim()
      Rec 'echoctl_status' ($LASTEXITCODE -eq 0) $out
    }
  }
  $bad = @($results | Where-Object { -not $_.ok })
  if ($bad.Count -gt 0) { Fail $EXIT_USAGE ("preflight failed: " + (($bad | ForEach-Object { $_.name }) -join ', ')) }
  Write-Host 'preflight ok'
  exit $EXIT_OK
}

# ---- -Tail -------------------------------------------------------------------------------------
if ($Tail -gt 0) {
  if (-not (Test-Path $StreamFile)) { Fail $EXIT_USAGE "no stream file at $StreamFile" }
  Get-Content -Path $StreamFile -Tail $Tail
  exit $EXIT_OK
}

if ($Check) { Invoke-Preflight }

# ---- Prompt ------------------------------------------------------------------------------------
if ($Prompt -and $PromptFile) { Fail $EXIT_USAGE 'use -Prompt or -PromptFile, not both' }
if ($PromptFile) {
  if (-not (Test-Path $PromptFile)) { Fail $EXIT_USAGE "prompt file not found: $PromptFile" }
  $Prompt = [IO.File]::ReadAllText((Resolve-Path $PromptFile).Path, $Utf8)
}
if (-not $Prompt -or -not $Prompt.Trim()) { Fail $EXIT_USAGE 'no prompt: pass -Prompt or -PromptFile (or -Check / -Tail)' }
if ($TimeoutSec -lt 1) { Fail $EXIT_USAGE '-TimeoutSec must be >= 1' }

$ItemIds = @()
if ($Batch) {
  $ItemIds = @([regex]::Matches($Prompt, '(?m)^\s*ITEM\s+([A-Za-z0-9._-]+)\s*:') | ForEach-Object { $_.Groups[1].Value } | Select-Object -Unique)
  if ($ItemIds.Count -eq 0) { Fail $EXIT_USAGE '-Batch needs `ITEM <id>:` lines in the prompt' }
  $Prompt += "`n`nBatch rules: answer every item on its own line as `ITEM <id>: DONE|FAILED|SKIPPED - <note>`. " +
             "End the reply with a block `ACCOUNTING:` followed by lines `total: N`, `done: N`, `failed: N`, `skipped: N`."
}

# ---- Lock (stale-pid takeover) -----------------------------------------------------------------
function Get-Lock {
  if (-not (Test-Path $LockFile)) { return $null }
  try { return (Get-Content -Raw -Path $LockFile | ConvertFrom-Json) } catch { return $null }
}

function Enter-Lock([string]$Sid) {
  $body = ([ordered]@{ pid = $PID; started_at = (Get-Date).ToUniversalTime().ToString('o'); sid = $Sid } | ConvertTo-Json -Compress)
  for ($try = 0; $try -lt 3; $try++) {
    try {
      $fs = [IO.File]::Open($LockFile, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
      try { $bytes = $Utf8.GetBytes($body); $fs.Write($bytes, 0, $bytes.Length) } finally { $fs.Dispose() }
      return
    } catch [IO.IOException] {
      $cur = Get-Lock
      if ($cur -and $cur.pid -and (Test-PidAlive ([int]$cur.pid)) -and ([int]$cur.pid -ne $PID)) {
        Fail $EXIT_LOCK "lock held by pid $($cur.pid) since $($cur.started_at) (sid $($cur.sid))"
      }
      Remove-Item -Force -ErrorAction SilentlyContinue $LockFile   # stale: owner is gone, take over
    }
  }
  Fail $EXIT_LOCK 'could not acquire the lock'
}

function Update-LockSid([string]$Sid) {
  $cur = Get-Lock
  if ($cur -and [int]$cur.pid -eq $PID) {
    [IO.File]::WriteAllText($LockFile, ([ordered]@{ pid = $PID; started_at = $cur.started_at; sid = $Sid } | ConvertTo-Json -Compress), $Utf8)
  }
}

function Exit-Lock {
  $cur = Get-Lock
  if ($cur -and [int]$cur.pid -eq $PID) { Remove-Item -Force -ErrorAction SilentlyContinue $LockFile }
}

# ---- Session -----------------------------------------------------------------------------------
if ($New) {
  $old = Get-Sid
  if ($old) { Add-Content -Path $HistoryFile -Value $old -Encoding UTF8; Remove-Item -Force $SidFile }
}
$Sid = Get-Sid

if (-not (Get-Command $ClaudeExe -ErrorAction SilentlyContinue)) { Fail $EXIT_USAGE "'$ClaudeExe' not found on PATH (run -Check)" }

Enter-Lock $Sid

$exitCode = $EXIT_OK
$proc = $null
$timer = $null
try {
  $cfg = Write-EffectiveMcpConfig
  $argv = @('-p', '--model', $Model, '--output-format', 'stream-json', '--verbose', '--mcp-config', $cfg)
  $allowed = Get-EffectiveTools
  if ($allowed.Count -gt 0) { $argv += '--allowedTools'; $argv += $allowed }
  if ($Sid) { $argv += '--resume'; $argv += $Sid }

  $psi = New-Object System.Diagnostics.ProcessStartInfo
  $psi.FileName = (Get-Command $ClaudeExe).Source
  $psi.Arguments = (($argv | ForEach-Object { Quote-Arg $_ }) -join ' ')
  $psi.UseShellExecute = $false
  $psi.RedirectStandardInput = $true
  $psi.RedirectStandardOutput = $true
  $psi.RedirectStandardError = $true
  $psi.CreateNoWindow = $true
  $psi.StandardOutputEncoding = $Utf8

  $proc = New-Object System.Diagnostics.Process
  $proc.StartInfo = $psi

  # Events are queued and drained by the main loop below (Wait-Event), so nothing depends on a
  # blocking line read returning.
  $src = "e3dagent.$PID"
  Register-ObjectEvent -InputObject $proc -EventName OutputDataReceived -SourceIdentifier "$src.out" | Out-Null
  Register-ObjectEvent -InputObject $proc -EventName ErrorDataReceived  -SourceIdentifier "$src.err" | Out-Null

  # Watchdog: fires once after TimeoutSec and kills claude whether or not it printed anything.
  $script:TimedOut = $false
  $timer = New-Object System.Timers.Timer
  $timer.Interval = [double]($TimeoutSec * 1000)
  $timer.AutoReset = $false
  Register-ObjectEvent -InputObject $timer -EventName Elapsed -SourceIdentifier "$src.watchdog" | Out-Null

  [IO.File]::WriteAllText($StreamFile, '', $Utf8)
  [void]$proc.Start()
  $timer.Start()
  $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSec)
  $proc.BeginOutputReadLine()
  $proc.BeginErrorReadLine()

  # Prompt on STDIN (UTF-8, no BOM), then close so claude sees EOF.
  $bytes = $Utf8.GetBytes($Prompt)
  $proc.StandardInput.BaseStream.Write($bytes, 0, $bytes.Length)
  $proc.StandardInput.BaseStream.Flush()
  $proc.StandardInput.Close()

  $assistantText = New-Object System.Text.StringBuilder
  $resultText = $null
  $isError = $false
  $newSid = ''

  function Kill-Claude {
    try { if ($proc -and -not $proc.HasExited) { $proc.Kill() } } catch { }
    # also reap children (MCP stdio servers) on Windows PowerShell hosts
    try { & taskkill.exe /PID $proc.Id /T /F 2>$null | Out-Null } catch { }
  }

  function Handle-Line([string]$Line) {
    if ([string]::IsNullOrWhiteSpace($Line)) { return }
    [IO.File]::AppendAllText($StreamFile, $Line + "`n", $Utf8)
    try { $ev = $Line | ConvertFrom-Json } catch { return }
    if ($ev.session_id) { $script:newSid = [string]$ev.session_id }
    if ($ev.type -eq 'assistant' -and $ev.message.content) {
      foreach ($c in $ev.message.content) { if ($c.type -eq 'text') { [void]$script:assistantText.AppendLine($c.text) } }
    } elseif ($ev.type -eq 'result') {
      $script:resultText = [string]$ev.result
      $script:isError = [bool]$ev.is_error
    }
  }

  while ($true) {
    $e = Wait-Event -SourceIdentifier "$src.*" -Timeout 1
    while ($e) {
      $evName = $e.SourceIdentifier
      if ($evName -eq "$src.watchdog") { $script:TimedOut = $true; Kill-Claude }
      elseif ($evName -eq "$src.out") { Handle-Line ([string]$e.SourceEventArgs.Data) }
      elseif ($evName -eq "$src.err") { if ($e.SourceEventArgs.Data) { [Console]::Error.WriteLine($e.SourceEventArgs.Data) } }
      Remove-Event -EventIdentifier $e.EventIdentifier
      $e = Get-Event -SourceIdentifier "$src.*" -ErrorAction SilentlyContinue | Select-Object -First 1
    }
    # Independent deadline check: holds even if the timer event were lost.
    if (-not $script:TimedOut -and [DateTime]::UtcNow -ge $deadline -and -not $proc.HasExited) { $script:TimedOut = $true; Kill-Claude }
    if ($script:TimedOut) { break }
    if ($proc.HasExited) {
      $proc.WaitForExit()   # flushes the async readers
      Start-Sleep -Milliseconds 200
      foreach ($ev2 in @(Get-Event -SourceIdentifier "$src.*" -ErrorAction SilentlyContinue)) {
        if ($ev2.SourceIdentifier -eq "$src.out") { Handle-Line ([string]$ev2.SourceEventArgs.Data) }
        Remove-Event -EventIdentifier $ev2.EventIdentifier
      }
      break
    }
  }

  if ($newSid) { Set-Sid $newSid; Update-LockSid $newSid }
  $text = if ($resultText) { $resultText } else { $assistantText.ToString() }

  if ($script:TimedOut) {
    Write-Host $assistantText.ToString()
    $exitCode = $EXIT_TIMEOUT
    [Console]::Error.WriteLine("e3d-agent: timeout after ${TimeoutSec}s, claude killed")
  } else {
    Write-Host $text
    if ($Transcript) { [IO.File]::WriteAllText($Transcript, $text, $Utf8) }
    if ($proc.ExitCode -ne 0 -or $isError) {
      [Console]::Error.WriteLine("e3d-agent: claude failed (exit $($proc.ExitCode))")
      $exitCode = $EXIT_USAGE
    } elseif ($Batch) {
      $problems = New-Object System.Collections.ArrayList
      $answered = @([regex]::Matches($text, '(?m)^\s*ITEM\s+([A-Za-z0-9._-]+)\s*:') | ForEach-Object { $_.Groups[1].Value } | Select-Object -Unique)
      foreach ($id in $ItemIds) { if ($answered -notcontains $id) { [void]$problems.Add("missing ITEM $id") } }
      $am = [regex]::Match($text, '(?ms)^\s*ACCOUNTING:\s*(.*)\z')
      if (-not $am.Success) { [void]$problems.Add('no final ACCOUNTING: block') }
      else {
        $n = @{}
        foreach ($m in [regex]::Matches($am.Groups[1].Value, '(?m)^\s*(total|done|failed|skipped)\s*[:=]\s*(\d+)')) { $n[$m.Groups[1].Value] = [int]$m.Groups[2].Value }
        if (-not $n.ContainsKey('total')) { [void]$problems.Add('ACCOUNTING: has no total') }
        else {
          if ($n['total'] -ne $ItemIds.Count) { [void]$problems.Add("ACCOUNTING total $($n['total']) != $($ItemIds.Count) items") }
          $sum = 0; foreach ($k in 'done', 'failed', 'skipped') { if ($n.ContainsKey($k)) { $sum += $n[$k] } }
          if ($sum -ne $n['total']) { [void]$problems.Add("ACCOUNTING done+failed+skipped $sum != total $($n['total'])") }
        }
      }
      if ($problems.Count -gt 0) {
        [Console]::Error.WriteLine('e3d-agent: accounting failed: ' + ($problems -join '; '))
        $exitCode = $EXIT_ACCOUNTING
      }
    }
  }
} finally {
  if ($timer) { $timer.Stop(); $timer.Dispose() }
  if ($proc -and -not $proc.HasExited) { try { $proc.Kill() } catch { } }
  Get-EventSubscriber | Where-Object { $_.SourceIdentifier -like "e3dagent.$PID.*" } | Unregister-Event -ErrorAction SilentlyContinue
  Exit-Lock
}
exit $exitCode
