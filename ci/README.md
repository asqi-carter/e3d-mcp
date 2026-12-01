# Live validation on the Emulate3D host

The Windows validation run is `ci/win-validate.sh <sha>`, which copies `ci/validate-win.ps1` to the Emulate3D host over ssh
and runs it there. It needs `E3D_HOST` (ssh target of the Emulate3D host, e.g. `<e3d-host>`) and `E3D_CI_DIR` (remote work
directory, e.g. `C:/Users/example/e3d-ci`). If you run it from a CI system, set `E3D_CI_RUNNER` (the runner label for the
Linux test job and the validation job) and pass `E3D_HOST` and `E3D_CI_DIR` to the validate step as environment variables.

| Job | Does |
|---|---|
| `linux-tests` | `make test` (pytest + bridge compile against `.localfeed/ref`) |
| `win-validate` | needs `linux-tests`; `concurrency: {group: e3d-host, cancel-in-progress: false}` so runs queue rather than cancel mid-validation; `bash ci/win-validate.sh <sha>` |

## Setting up the box: install, start, validate

Run in this order on the Emulate3D box (**all pending bench verification**; see `agent/README.md` for details):

1. `agent\install-e3d-mcp.ps1 -Verify`: creates `%LOCALAPPDATA%\e3d-mcp\venv`, installs the package, registers and starts
   the `e3d-mcp` scheduled task.
2. `agent\start-e3d.ps1 -Document <name in Desktop\e3ddemos>`: in the interactive desktop session, launches
   Emulate3D, starts the web server on `:9080` and runs `e3d_bridge ensure`.
3. `ci/win-validate.sh <sha>` (this directory): the gates below.

`validate-win.ps1` picks its Python as `E3D_CI_PYTHON` if set, else
`%LOCALAPPDATA%\e3d-mcp\venv\Scripts\python.exe` when it exists, else `python`. The venv and
`run-e3d-mcp.cmd` live in `%LOCALAPPDATA%\e3d-mcp`, outside the checkout, because Gate 1 runs `git clean -fdx` in
the checkout, which would delete them; the checkout is only the `pip install -e .` source. Gate names are unchanged.

## Stopping the service

`Stop-E3dService` (the same function in `agent\install-e3d-mcp.ps1` and `ci\validate-win.ps1`; the driver is copied
to the Emulate3D host alone, so it cannot dot-source the other file) stops the scheduled task and then the process listening on the
service port (8786). The listener is the base `Python312\python.exe`, a child of the venv python, itself a child of
`e3d-mcp.exe`, so the listener's own image is not under the venv. The function walks `ParentProcessId` via
`Win32_Process` (at most 5 levels up from the 8786 owner) and stops the topmost ancestor whose image is under
`%LOCALAPPDATA%\e3d-mcp\venv` with `taskkill /T /F /PID` (the whole tree). Stopping the task alone leaves
`e3d-mcp.exe` running and locked, which breaks `pip install -e .`. A chain with no venv ancestor is never stopped.
It is used by the installer (install and `-Uninstall`) and by gates 1 and 2.

## Files

- `win-validate.sh <sha>`: copies `validate-win.ps1` and `mcpcall.py` under unique names (`...-<epoch>-<pid>`)
  into `$E3D_CI_DIR` on `$E3D_HOST` (`ssh` / `scp`), runs the driver, removes the copies on exit (also on
  failure). Exit status comes from the **last** `RESULT_JSON:` line: `0` all gates ok, `1` a gate failed,
  `2` no `RESULT_JSON:` line (driver crashed, ssh failed). `64` is a usage error. Host config: `E3D_HOST` and
  `E3D_CI_DIR` come from the environment; if either is unset the script reads `KEY=VALUE` lines (not sourced; blank
  lines and `#` comments ignored) from `$E3D_CI_CONFIG` if set, else `ci/local.env` next to the script. Environment
  values win over the file. If either is still empty it prints `win-validate: set E3D_HOST and E3D_CI_DIR (env or
  ci/local.env, see ci/local.env.example)` to stderr and exits `2` before any ssh call. There is no tracked default.
  Copy `ci/local.env.example` to `ci/local.env` (untracked) and fill in the placeholders. Env overrides for testing:
  `SSH_BIN`, `SCP_BIN`. The ssh command passes `-File`, `-Sha` and `-McpCall` values
  **unquoted**: the host's ssh shell is `cmd.exe`, which would hand single quotes to PowerShell literally.
- `validate-win.ps1 -Sha <sha> -McpCall <path>`: the five gates below. Prints
  `RESULT_JSON:{"sha":..,"gates":[{"name":..,"ok":..,"detail":..}],"ok":..}`. A failed gate skips the rest.
- `mcpcall.py [--timeout S] <tool> [<json-args>]`: stdlib-only streamable-HTTP MCP client for `http://127.0.0.1:8786/mcp`
  (override with `E3D_MCP_URL`). Prints the result JSON. `<json-args>` may be inline JSON, `@file` or `-`
  (stdin); the driver uses `@file` because Windows PowerShell strips embedded quotes from native arguments.
  Exit 0 = answered (typed refusals are answers), 1 = transport failure, 2 = usage.
  **Timeout:** `--timeout S` (seconds, a positive number) sets the client timeout per HTTP request. Without the flag the
  env var `E3D_MCP_TIMEOUT_S` is used, and the default is 1800 s. A bad value (not a number, zero, negative) is a usage
  error, exit 2. A timeout exits 1 with an error that names the seconds and the `--timeout` flag. Long
  `e3d_observe` series and replays need a large value; `e3d_observe series` also takes `max_s` (wall seconds) to stop
  cleanly with `stopped: "time"`. `validate-win.ps1` passes `E3D_MCP_TIMEOUT_S` through to every `mcpcall.py` call
  as `--timeout` when it is set, and `win-validate.sh` forwards it over ssh (`E3D_MCP_TIMEOUT_S=900 bash ci/win-validate.sh <sha>`).

## Gates

| # | Name | Checks |
|---|---|---|
| 1 | `checkout_install` | stops the task and the service (`Stop-E3dService`, because the running `e3d-mcp.exe` is locked), clean checkout of the sha in `%USERPROFILE%\e3d-mcp` (override with `E3D_REPO_DIR`), then `pip install -e .` |
| 2 | `service_restart_version` | stop (`Stop-E3dService`) and start scheduled task `e3d-mcp`; `e3d_health.service_version` equals `service/__init__.py` |
| 3 | `demo3d_responding` | `Demo3D` process Responding; `:9080` answers (TCP + `upstream_reachable`) |
| 4 | `document_open_bridge_ensure` | `e3d_document save_copy name=ci-gate4 overwrite=true` (so the open is not refused with `unsaved_ai_changes`), then `e3d_document open <Desktop>\e3ddemos\e3d-ci-base.demo3d`, then `e3d_bridge ensure` (compiles this commit's bridge in the real app) |
| 5 | `live_contract_checks` | (`E3D_CI_PROPERTY` defaults to `Width`; a `readonly_property` refusal says "read-only; set E3D_CI_PROPERTY to a writable property") `e3d_status` ok; `e3d_set` round trip verified on the CI-only visual (value restored); `e3d_run until time>=2` met; `e3d_tags configure` to a LAN address refused `target_not_emulator`; `document_reset` refused `forbidden_upstream_tool` |

The service exposes no `document_reset` tool, so check 5e attempts it through the installed package's own
`Upstream.call`, where the guard refuses before any HTTP request.

## Safety

The driver only **opens** `e3d-ci-base.demo3d`; it never saves over it and never touches the `e3d-night`
or `mcp-base` files. The model is reset to t=0 before and after the run check.

## Operator prerequisites on the Emulate3D host (not verifiable from the sandbox)

- `ssh <e3d-host>` works non-interactively for the runner user; `%USERPROFILE%\e3d-mcp` is a git checkout with `origin`.
- Scheduled task `e3d-mcp` runs the service on `127.0.0.1:8786` (installed by `agent\install-e3d-mcp.ps1`); the
  `%LOCALAPPDATA%\e3d-mcp\venv` python is used, else `python` (or `E3D_CI_PYTHON`) on PATH.
- `<Desktop>\e3ddemos\e3d-ci-base.demo3d` exists and contains a visual `CI_Probe` with a numeric property
  (`E3D_CI_PROPERTY` defaults to `Width`, which must be writable (a `readonly_property` refusal in gate 5 says "read-only; set E3D_CI_PROPERTY to a writable property"); `E3D_CI_VISUAL` overrides the visual) and a model that reaches `time>=2`.
- Demo3D is running with its MCP server on `:9080` (started by `agent\start-e3d.ps1`).

Status: pending bench verification. A live run needs the Emulate3D host; to run it by hand (with `E3D_HOST` and `E3D_CI_DIR` set):
`bash ci/win-validate.sh $(git rev-parse HEAD)`.
