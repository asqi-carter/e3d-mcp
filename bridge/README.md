# E3dBridge

In-app C# tools (`e3db_*`) that run inside Emulate3D 2026 and fill the gaps in its built-in MCP server:
UI-thread-safe reset, exact run-for / run-until, verified property writes, screenshots, tag-server
config, live tag read/force, and `e3db_health` (`{bridge_version, features[]}`).
The e3d-mcp service (`e3d_*` tools) calls them; agents never see them directly. See the README sections "Architecture" and "Tools".

## Files

| File | Purpose |
|---|---|
| `E3dBridge.cs` | The bridge source: class `E3dBridgeTools` (tools) and `E3dBridgeSkills` (skill provider, returns null). |
| `E3dBridge.csproj` | The **in-app** project file. **Emulate3D compiles this one**, inside the open model, when the bridge is injected (`modify_source_within_project`). It imports `..\Demo3D.targets`, which only exists inside the app's project tree, and references `ModelContextProtocol` 1.4.0 (the version the host loads). |
| `E3dBridgeRestart.cs` | The recovery test: class `E3dBridgeRestartTests` (derives `Demo3D.TestRunner.Emulate3DTestFixture`) with one `[Emulate3DTest]`. See "Restart project" below. |
| `E3dBridgeRestart.csproj` | The in-app project file for the restart project: NUnit 3.14.0, the same `..\Demo3D.targets` import and root namespace as `E3dBridge.csproj`. A second script project in the document, compiled by `ensure` after `E3dBridge`. |
| `build/E3dBridge.Linux.csproj` | The **Linux gate**. It compiles the same `E3dBridge.cs` against the reference assemblies in `.localfeed/ref` (`net10.0-windows`, `EnableWindowsTargeting`), so `make test` catches compile errors without Windows or Emulate3D. It is never shipped and never loaded by the app. |

The in-app and gate projects share the source files and nothing else. `E3dBridge.csproj` cannot be built on Linux (no
`Demo3D.targets`); the gate cannot run in the app (no real runtime). Keep both in step: if you add a package
reference or a source file to one, check the other.

## Creating the projects (`ensure` on a document without them)

`modify_source_within_project` only edits an existing script project (on a fresh document it replies
`No matching script found`). So `e3d_bridge(action="ensure")` calls `get_scripts` before compiling. For each of
`E3dBridge`, then `E3dBridgeRestart` (restart only on the `bridge_missing` path), that is not listed under any script
type, it calls `create_c_sharp_project` with `{"options": {"Visual": {"Name": <host>}, "Name": <project>, "CSharpType": 0}}`
and then compiles as usual. The template file the call creates is `<project>.cs`; our bundled source overwrites it.

- Host: one script per visual. Candidates are the `enumerate_document` names in reply order. A reply
  `{"ErrorMessage":"Visual already has a script"}` moves to the next candidate (at most 30 tries per project; hosts already
  used in the run are not retried). Any other failure stops. With no host, `ensure` raises `bridge_missing`
  "no script-free visual to host <project>".
- The result (and the error state) carries `created: {project: host}`; it is empty when nothing was created.
- An empty `get_scripts` body (`empty upstream result`, not `is_error`) means the document has no scripts: an empty list,
  in `ensure` and in the scripted-test gate. An `is_error` reply still fails closed. If `get_scripts` fails or cannot be
  parsed, `ensure` creates nothing and compiles as before.
- Pending bench verification on a machine with Emulate3D (not run here; the unit tests use a fake upstream): on a
  document with no scripts, call `e3d_bridge(action="ensure")` and check `created` names two script-free visuals, then
  `e3d_bridge(action="status")`. Whether the scene root accepts a script is unproven.

## Restart project (`E3dBridgeRestart`)

A document that was just opened, or whose web server was restarted after a failed compile, has no `e3db_*` tools, so
nothing is left to call `e3db_restart_mcp`. `e3d_bridge(action="ensure")` then uses Emulate3D's built-in
`run_scripted_tests` instead:

1. It compiles `E3dBridge`, then `E3dBridgeRestart` (`modify_source_within_project`, `Type` 0), creating either first when absent (above). A compile error in
   either gives `bridge_compile_failed` and nothing is restarted.
2. It calls `get_scripts`. `run_scripted_tests` runs every test of every script project in the document, so it goes on
   only if every `Project` entry is `E3dBridge` or `E3dBridgeRestart`, or if the caller passed `run_document_tests=True`.
   A failed or unparsable `get_scripts` reply stops it (fail closed); an empty body counts as no scripts.
3. It writes the arm file `%LOCALAPPDATA%\e3d-mcp\bridge-restart.arm` (`{"nonce": ..., "created_utc": ...}`), calls
   `run_scripted_tests`, and looks for `e3d-bridge-restart nonce=<nonce>` in the reply. Then it polls for `e3db_health`.
4. Otherwise it falls back to the manual hint (Web Configuration -> Stop, then Start). The result and the error state say
   `restart: "scripted_test"` or `"manual"` and list the `Project` entries that blocked it. The arm file is never left behind.

The test only acts on an arm file that exists and is younger than two minutes. It deletes the file first, prints the nonce
line, and calls `RestartServerAsync()` on the UI thread after a short delay (the `E3dbRestartMcp` pattern), so the test run
can still reply. With no arm file, or an unreadable or stale one, it passes and does nothing; it never throws. So a later
`run_scripted_tests` run (yours or anyone's) does not restart the server.

The `bridge_outdated` path (an old bridge is loaded) still restarts through `e3db_restart_mcp`.

Not covered by the Linux gate: that Emulate3D compiles this project, that `run_scripted_tests` finds the test, that
the real `get_scripts` / `run_scripted_tests` replies match the shapes the service parses, and that the restart brings the
`e3db_*` tools back. Pending bench verification on a machine with Emulate3D: open a document with no bridge, call
`e3d_bridge(action="ensure")`, and check `restart: "scripted_test"` in the result, then `e3d_bridge(action="status")`.

## Building

`make bridge-build` (part of `make test`) builds the gate with `BridgeSrc=$(BRIDGE_SRC)`; `BRIDGE_SRC` defaults to
this directory and the gate compiles `*.cs` directly in it (non-recursive), so it covers `E3dBridge.cs` and `E3dBridgeRestart.cs`. It needs `Demo3D.Core.dll` in
`$(E3D_REF_DIR)` (see `.localfeed/README.md`).

## Contract

- Every `[McpServerTool]` returns `McpResult<T>` or `Task<McpResult<T>>`, never a bare string: the string overload of
  `ExecuteMcpCommand` swallows exceptions (bug B7).
- Failures are `Result = {"e3db_error":{"code","message"}}` (no ErrorMessage: live it arrives as an empty body) with a code from the README "Error codes" list. Unexpected exceptions and timeouts
  use `app_not_responding`.
- No late-bound typing. `BridgeVersion` (top of `E3dBridgeTools`) must equal the service's `BRIDGE_MIN_VERSION`.
- The in-app behaviour (UI-thread marshalling, read-back, run timing) is not covered by the Linux gate. It needs a
  live check on a machine with Emulate3D: inject the bridge into a throwaway model and call `e3db_health` and `e3db_status`.
