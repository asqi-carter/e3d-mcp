---
name: e3d-safe-documents
description: Save a copy of the open Emulate3D document, open a document or a fresh copy of the template, and clear the unsaved-changes gate without losing AI work. Use when you need to keep your work in a named file, switch models, or start from a clean copy.
---

# Save, open and open a copy safely

`e3d_document` has four actions: `save_copy`, `open`, `open_copy` and `new`. Replacing the open document is gated so
AI work is never dropped by accident.

## Steps

1. `e3d_status()`. Note the document name and path in `state`.
2. Keep your work: `e3d_document(action="save_copy", name="my-line-v1")`. `name` is a bare file name. The file is
   `<Desktop>\e3ddemos\my-line-v1.demo3d`. Read the reply (`path`, `bytes`, `document`, `bridge`).
3. Start from a fresh copy of the template: `e3d_document(action="open_copy", name="my-line-v2")`. It copies the
   default template `<Desktop>\e3ddemos\e3d-ci-base.demo3d` to `<name>.demo3d` and opens the copy. Another template:
   `template="<name or path>"`.
4. Open an existing file: `e3d_document(action="open", path="<full path>.demo3d")`.
5. If `open` or `open_copy` is refused with `unsaved_ai_changes`, clear the gate with a save, then retry:
   `e3d_document(action="save_copy", name="my-line-v1")`, then the same `open_copy` or `open` call.
6. After a successful open the service ran `e3d_bridge ensure` for you. Read `bridge` in the reply, then call
   `e3d_status()` to confirm the new document and a healthy bridge.

## Gotchas

- The gate: `open` and `open_copy` refuse with `unsaved_ai_changes` when this service wrote to the model since the
  document was opened (the Emulate3D process start, or the service's last `open` or `open_copy`) and no `save_copy` came
  after the last write. A `save_copy` clears it, and the record survives a service restart for the same document.
- A document that only carries a stored `AIModified` flag from its file, with no write by this service since it was
  opened, is let through. If the process start is unknown (a bridge older than 0.11.0) or the audit log cannot be read,
  the gate refuses.
- The gate cannot see writes made outside the service (Emulate3D's own assistant, or the built-in MCP used directly).
  Save a copy before you open another document if any of those touched the model.
- `needs_save` is shown by `e3d_status` but is not used for the gate; an AI write can leave it false.
- `new` is always refused with `invalid_value`: a new document has MCP off, HTTPS and the server stopped, which kills
  the connection. Use `open_copy`.
- `mcp-base` is protected. `save_copy` never writes it, even with `overwrite=true`.
- `name` has no path separator and no `..`; either gives `invalid_value`. An existing file is never replaced unless
  `overwrite=true`; ask before you set it. `open_copy` refuses an existing target the same way.
- In-app tools live in the document and are lost when it is replaced. The service ensures the bridge again, and the
  web server restarts about 1.5 s after the open. If it stays down, the reply's `warning` names the
  `start-e3d -Document <name>.demo3d -RestartServer` command; see `e3d-troubleshoot-bridge`.
- A document opened outside the service (in the Emulate3D window) has no bridge until `e3d_bridge(action="ensure")`.
- Installing the bridge is not counted as unsaved AI work.

## Verify

- [ ] `save_copy` returned a `path` and `bytes` above zero.
- [ ] After `open` or `open_copy`, `e3d_status` shows the expected document and no bridge warning.
- [ ] No `new` call was made, and no save used the name `mcp-base`.
- [ ] Any `overwrite=true` was a decision the user made.
