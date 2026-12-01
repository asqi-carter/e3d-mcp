---
name: e3d-troubleshoot-bridge
description: Diagnose and repair the connection between the service, the Emulate3D MCP server and the in-app E3dBridge, using e3d_health, e3d_status and e3d_bridge. Use when a tool reports bridge_missing, bridge_outdated, bridge_compile_failed, upstream_down or app_not_responding, or after a document was opened outside the service.
---

# Troubleshoot the bridge

Most tools call the in-app `E3dBridge` tools. When one fails, find which layer is down, then repair that layer.

## Steps

1. `e3d_health()`. It reports versions, the upstream URL, whether it is reachable and the tool count. Not reachable
   means `upstream_down`: go to step 6.
2. `e3d_status()`. Read `warnings`: a failing section is listed there instead of failing the call. Read `state` for
   the document and bridge.
3. `e3d_bridge(action="status")`. It returns `{bridge_version, features}`, or refuses with `bridge_missing` (no
   bridge in the document) or `bridge_outdated` (a bridge without the tool needed).
4. For `bridge_missing` or `bridge_outdated`: `e3d_bridge(action="ensure")`. It does nothing when status is ok.
   Otherwise it injects the bundled source, compiles it, restarts the web server, and waits up to 30 s for the bridge.
   Read `restart` in the reply: `scripted_test` or `manual`.
5. If `restart` is `manual`, read `blocking_projects`. These are other script projects in the document, so the
   service did not run scripted tests. Restart the web server in Emulate3D (Web Configuration -> Stop, then Start),
   then `e3d_bridge(action="status")`. To let ensure run the document's scripted tests, only after you checked they
   are safe: `e3d_bridge(action="ensure", run_document_tests=true)`.
6. For `upstream_down`: start Emulate3D and enable its built-in MCP server, check the upstream URL, or restart the
   running web server from a Windows shell with
   `agent\start-e3d.ps1 -Document <name>.demo3d -RestartServer`. Then `e3d_health()` again.
7. For `bridge_compile_failed`: read the first 10 errors in the message. The web server was not restarted. Fix the
   cause (an unexpected edit of the bridge source, or a missing reference assembly) and run `ensure` again.
8. Confirm with `e3d_status()` that `warnings` is empty.

## Gotchas

- `app_not_responding` means Emulate3D may be busy or hung. The call was not retried and may or may not have applied.
  Look at the application window and read the state back before you repeat a write.
- After a failed compile do not restart the web server by hand: a restart after a failed compile drops all custom tools.
- Opening a document outside the service (in the Emulate3D window) loses the in-app tools until `e3d_bridge ensure`.
- After `e3d_document open` or `open_copy`, the service already runs ensure. If the reply warns that the web server
  stopped, use the `-RestartServer` command in it.
- With no bridge there is no tool to restart the server. Ensure then restarts it through a scripted test
  (`E3dBridgeRestart`), which runs every scripted test in the document; it only does that when the document's other
  script projects are just the bridge's own. Otherwise `restart` is `manual`.
- `ensure` is not counted as unsaved AI work by the open gate.
- `e3d_health` does not read the model. For document or scene state call `e3d_status`.

## Verify

- [ ] `e3d_health` shows the upstream reachable.
- [ ] `e3d_bridge(action="status")` returns a `bridge_version` and no error.
- [ ] `e3d_status` has an empty `warnings` list.
- [ ] If you restarted the server by hand, you said so, and why `restart` was `manual`.
