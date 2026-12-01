# Scripts for the Emulate3D host

Order: **install** the service, **start** Emulate3D, then **validate** (see `ci/README.md`).

| Step | Script | Runs in |
|---|---|---|
| 1 | `agent\install-e3d-mcp.ps1` | any PowerShell session of the box user |
| 2 | `agent\start-e3d.ps1` | the interactive desktop session (it drives the Demo3D UI) |
| 3 | `ci\validate-win.ps1` (via `ci/win-validate.sh`) | driven over ssh by CI |

Both scripts below are **pending bench verification**: they have only been checked by the text tests in
`service/tests/test_win_scripts.py`, because the sandbox has no Windows, PowerShell or Demo3D.

## install-e3d-mcp.ps1

```powershell
powershell -ExecutionPolicy Bypass -File agent\install-e3d-mcp.ps1 [-RepoDir <path>] [-Port 8786] [-Uninstall] [-Verify]
```

`-RepoDir` defaults to `%USERPROFILE%\e3d-mcp` and must already be a git checkout (exit 1 otherwise); the script never clones and never handles
credentials. It creates `%LOCALAPPDATA%\e3d-mcp\venv` if missing, runs `pip install -e .` in it (the checkout is
only the install source), writes `%LOCALAPPDATA%\e3d-mcp\run-e3d-mcp.cmd` (sets `E3D_BIND=127.0.0.1` and `E3D_PORT`, runs the venv's `e3d-mcp`, appends output
to `%LOCALAPPDATA%\e3d-mcp\service.log`), registers the scheduled task `e3d-mcp` (current user, at logon,
interactive, restart on failure, no time limit) and starts it. `-Verify` waits up to 60 s for `e3d_health` over
MCP HTTP on `127.0.0.1:<Port>`. `-Uninstall` only stops and removes the task. Re-running upgrades in place.

The venv and the `.cmd` are deliberately **outside the checkout**: Gate 1 of `ci/validate-win.ps1` runs
`git clean -fdx` in the checkout, which would delete a `.venv` or `run-e3d-mcp.cmd` kept there.

Notes from the first run on the box:

- **Clone over SSH.** Put the checkout there with an SSH remote (`git clone git@<host>:<path>.git`) before running the
  script; it does not clone and never handles credentials.
- **The task user is the process identity**, `[Security.Principal.WindowsIdentity]::GetCurrent().Name`, not
  `USERDOMAIN\USERNAME`: over ssh `USERDOMAIN` is `WORKGROUP`.
- **uvicorn logs at `warning`**, so `service.log` stays empty while the service is healthy. Check that port 8786 is
  listening with `netstat -ano | findstr :8786`, or call `e3d_health` (`-Verify` does this).
- **The task shows a console window** (it runs `cmd.exe /c run-e3d-mcp.cmd` in the interactive session). Leave it open;
  closing it stops the service.
- **Stopping the service walks the parent chain.** The listener on 8786 is the base `Python312\python.exe`, a child of
  the venv python, itself a child of `e3d-mcp.exe`. `Stop-E3dService` (install and `-Uninstall`) walks `ParentProcessId`
  via `Win32_Process` (max 5 levels) and runs `taskkill /T /F /PID` on the topmost ancestor under
  `%LOCALAPPDATA%\e3d-mcp\venv`.
- **The save prompt's buttons have no Invoke.** When Demo3D asks whether to save a document, UI Automation cannot
  press its buttons; answer with `n` (SendKeys).

| Code | Meaning |
|---|---|
| 0 | ok |
| 1 | usage or prerequisite (not a git checkout, no python, bad port) |
| 2 | an install step failed (venv, pip, launcher, task) |
| 3 | `-Verify`: `e3d_health` did not answer |

## start-e3d.ps1

```powershell
powershell -ExecutionPolicy Bypass -File agent\start-e3d.ps1 -Document e3d-ci-base.demo3d [-Edition 'Emulate3D Ultimate'] [-RestartServer] [-TimeoutSec 300]
```

`-Document` is a file in `<Desktop>\e3ddemos`. Run it in the logged-in desktop session, not session 0. It uses
UI Automation Invoke and SendKeys only; it never drives the mouse. One line per step, then
`RESULT_JSON:{"steps":[{name, ok, detail}], "ok": ..}`.

| Step | Does |
|---|---|
| `already_running` | exit 2 when a `Demo3D` process exists, unless `-RestartServer` (then launch and dialogs are skipped) |
| `launch` | starts `Demo3D.exe "<doc>"` from the Emulate3D 2026 install folder (`E3D_INSTALL_DIR` overrides the search) |
| `dialogs` | 'Select Edition (2026)': pick `-Edition`, OK; 'Disclaimer': Accept. Dialogs are looked up among the top-level Demo3D windows and among each one's child Window elements (the Warning and Disclaimer dialogs open as children of the main window) |
| `immediate_window` | Use an already-open Immediate Window input (a `textEdit` wider than 600 px; the Catalogs search box is narrower) and do not invoke the button; otherwise Invoke 'Immediate Window' and use the widest `textEdit` that was not there before. The step detail says which way it went. When the button is not found the ribbon may not be realized yet: the script selects another ribbon tab (`Arrange`, then `Visualization`, the live names), then `Home` (SelectionItemPattern), and searches again |
| `server_start` | Foreground Demo3D (see below), focus the input, SendKeys `App.WebConfiguration.StartServerAsync()` (`RestartServerAsync()` with `-RestartServer`), confirm the method name is echoed in the output pane (`textOutput`, TextPattern) or the 'Warning' dialog shows, then Invoke `Accept` in the 'Warning' dialog. The detail says `landed on attempt N` |
| `port` | wait for TCP 9080 on 127.0.0.1 |
| `bridge` | e3d-mcp `e3d_bridge` `ensure`, then `e3d_status`, over MCP HTTP on 127.0.0.1:8786. On success the detail ends with `created=<json>` (project -> host visual) and `restart=<scripted_test\|manual>`; on error it ends with `state=<json>` |

| Code | Meaning |
|---|---|
| 0 | ok |
| 1 | usage (no/unknown `-Document`, session 0) |
| 2 | Demo3D already running |
| 3 | launch or dialogs failed |
| 4 | immediate window failed, or Demo3D is not the foreground window |
| 5 | port 9080 (or the server start) failed |
| 6 | bridge `ensure` or `e3d_status` failed |

**Foreground rule.** SendKeys goes to whichever window has the foreground, so before the server step types anything the
script brings the Demo3D main window forward: an Alt key tap (`keybd_event` 0x12 down and up) followed by
`SetForegroundWindow(MainWindowHandle)`, through a small user32 wrapper (`SetForegroundWindow`, `GetForegroundWindow`,
`keybd_event`). It is keyboard only; the mouse is never driven. `GetForegroundWindow` must equal the main window handle;
the script tries up to three times and otherwise exits 4 with `Demo3D is not the foreground window; keys would go
elsewhere`. After `SetFocus()` on the input it checks `HasKeyboardFocus` and repeats the foreground step once when it
is false. After the keys it reads the output pane and, if neither the echo nor the Warning dialog shows within the
wait, repeats foreground, focus and send once, then continues to the port step.

Pending bench verification on the box (the UI Automation names are unchecked):
`powershell -File agent\install-e3d-mcp.ps1 -Verify`, then
`powershell -File agent\start-e3d.ps1 -Document e3d-ci-base.demo3d`, then `E3D_HOST=<e3d-host> E3D_CI_DIR=C:/Users/example/e3d-ci bash ci/win-validate.sh $(git rev-parse HEAD)`.

# e3d-agent

Reusable `claude` driver for the e3d-mcp service on the Emulate3D host (see the README section "e3d-agent"). It keeps one session per
project between calls, so a long Emulate3D job can be driven step by step.

## Install (Emulate3D host)

```powershell
powershell -ExecutionPolicy Bypass -File agent\install-e3d-agent.ps1 [-AddToPath] [-Verify] [-Echo]
```

Copies `e3d-agent.ps1`, `mcp.json` and an `e3d-agent.cmd` shim into `~\.e3d-agent\`. Re-running upgrades in
place and leaves session state alone.

## Use

```powershell
e3d-agent -Check                                   # preflight
e3d-agent -Prompt "open e3d-ci-base and report e3d_status"
e3d-agent -PromptFile job.txt -New -TimeoutSec 900 # fresh session
e3d-agent -Prompt "continue" -Transcript out.txt   # resumes the saved sid
e3d-agent -Tail 20                                 # last 20 stream events
e3d-agent -Batch -PromptFile items.txt             # items.txt holds "ITEM 1: ..." lines
```

| Flag | Meaning |
|---|---|
| `-Prompt` / `-PromptFile` | Prompt text. It is sent to claude on **STDIN**, never on the argv (argv truncates at embedded quotes). |
| `-Project` | State name (default `e3d`). Separate projects keep separate sessions and locks. |
| `-New` | Start a fresh session; the old sid moves to `.sid.history`. |
| `-TimeoutSec` | Watchdog limit (default 1800). |
| `-Check` | Preflight, then exit. |
| `-Echo` | Optional. Needs a separately installed logix-mcp and Logix Echo (neither is part of this repository); without `-Echo` the agent drives Emulate3D alone. Adds `mcp__logix-mcp` and the echoctl Bash allow-patterns to `-Tools`, keeps `logix-mcp` in the MCP config, and makes `-Check` run `echoctl --status`. |
| `-Batch` | Prompt must contain `ITEM <id>:` lines (else exit 1). The reply must answer every id with an `ITEM <id>:` line and end with an `ACCOUNTING:` block (`total:`, `done:`, `failed:`, `skipped:`), where `total` equals the item count and the three parts sum to it. |
| `-Tail N` | Print the last N lines of `<project>.stream.jsonl` and exit. |
| `-Transcript <file>` | Also write the final reply text to a file. |
| `-Model` | Pinned model id, default `claude-opus-5-5`. |
| `-Tools` | Space separated allow list, default `mcp__e3d-mcp Read Grep Glob`. |

## Preflight (`-Check`)

`claude` on PATH; `-Model` is a pinned id (aliases such as `opus` are refused); `e3d_health` answers on
`http://127.0.0.1:8786/mcp`; the `Demo3D` process is Responding; `e3d_bridge status` is ok; with `-Echo`,
`echoctl --status` succeeds. Any failure exits 1.

## State (`~\.e3d-agent\`)

| File | Content |
|---|---|
| `<project>.sid` | current claude session id |
| `<project>.sid.history` | earlier session ids, one per line |
| `<project>.lock` | `{pid, started_at, sid}`; a lock whose pid is dead is taken over |
| `<project>.stream.jsonl` | stream-json output of the last run |
| `<project>.mcp.json` | effective MCP config for the run (generated) |

## Exit codes

| Code | Meaning |
|---|---|
| 0 | ok |
| 1 | usage error or failed preflight (also: claude itself failed) |
| 2 | lock held by a live run |
| 3 | timeout: the watchdog killed claude (a timeout is never 0) |
| 4 | `-Batch` accounting failed |

## Watchdog

A `System.Timers.Timer` raises an event after `-TimeoutSec`; the main loop drains events with `Wait-Event`
(1 s tick) rather than blocking on a line read, so claude is killed even when it prints nothing. A second
deadline check in the same loop covers a lost timer event.

## MCP config

`mcp.json` registers `e3d-mcp` at `http://127.0.0.1:8786/mcp` and `logix-mcp`. The agent writes the effective
config per run and drops `logix-mcp` unless `-Echo` is given. The `logix-mcp` URL (`http://127.0.0.1:8776/mcp`)
is an assumption; edit `mcp.json` to match the real logix-mcp endpoint. `logix-mcp` is a separate project and is only needed with `-Echo`.

## Verification status

The sandbox cannot reach the Emulate3D host, claude or Demo3D, and has no PowerShell. Only the text-level tests in
`service/tests/test_agent_files.py` have run. Pending bench verification on the Emulate3D host:
`powershell -File agent\install-e3d-agent.ps1 -Verify`, then `e3d-agent -Prompt "call e3d_health"`, and a
silent-claude timeout check (`-TimeoutSec 5` with a stub `claude` that sleeps; expect exit 3).
