# Upstream fixtures (recorded 2026-10-26 23:45 ET)
These are raw JSON-RPC responses from Emulate3D 19.2.1.1's built-in MCP at `http://<e3d-host>:9080/mcp`. The model is `mcp-base` with the AsqiTools seed bridge loaded. Each file holds `{request, raw_transport, response}`.

Shapes worth knowing (all are real):
- Tool results are one text content block containing JSON: `{"Result": ...}` or `{"ErrorMessage": "..."}`. An ErrorMessage result does NOT set `isError` (see `call_get_property.json`).
- An exception inside a tool gives `isError: true` with the uninformative text `An error occurred invoking '<tool>'.` (`call_find_visual` with the wrong arg name earlier; `call_get_detailed_visual_information.json`; `call_asqi_read_tags.json` without a server).
- `list_servers` returns a CRLF text table, not JSON objects (`call_list_servers.json`).
- `asqi_status` returns an EMPTY text (bridge seed bug, `call_asqi_status.json`).
- `tools_list.json` has 61 tools (46 built-in + 15 seed `asqi_*`). Some advertise `execution.taskSupport: optional`.
- `initialize.json` instructions tell clients to call `get_capabilities` first and to use invariant-culture numbers and `(x, y, z)` vectors.

## live/ (Emulate3D host rerun 2026-11-23 night, Emulate3D 19.2.1.1, bridge 0.3.0)
Source: live-run notes against Emulate3D 19.2.1.1, rerun 2026-11-23 night (62095f6). Each file's
`source` key says which part is verbatim.
- `live/e3db_health.json`: the text prefix `{"result":"{\u0022bridge_version\u0022:\u00220.3.0\u0022,...` is verbatim
  (System.Text.Json escapes quotes as `\u0022`); the 23 `features` are the 0.3.0 tool names (the capture was truncated).
- `live/e3db_new_document.json`, `live/e3db_save_copy.json`: payloads verbatim; envelope and escaping as in the health capture.
- `live/bridge_failure_empty.json`: a 0.3.0 bridge failure arrives with no text ("empty upstream result", error text
  lost); the results file does not record the content list itself, so the empty `content` list is inferred.

Shapes these files exercise:
- Custom `e3db_*` tools reply camelCase: `{"result": "<payload as JSON text>"}`. Built-ins keep PascalCase `{"Result": ...}`
  (the top-level fixtures above).
- A bridge failure on bridge <0.4.0 is an EMPTY body; bridge 0.4.0 puts `{"e3db_error":{"code","message"}}` in `result`
  instead (built by `bridge_fail` in `fake_upstream.py`).
