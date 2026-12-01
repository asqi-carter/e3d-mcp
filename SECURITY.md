# Security

e3d-mcp lets an AI agent change a running Emulate3D model. This page lists what it can and cannot do, and how to
report a problem.

## What the agent can and cannot do

| Capability | Rule |
|---|---|
| Reach the service | The service listens on loopback (`127.0.0.1:8786`) by default. Any other bind address is refused at start (exit 3) unless `E3D_TOKEN` is set; then every request needs `Authorization: Bearer <token>` or gets 401. |
| Reach the built-in Emulate3D MCP | Not through the service. The service talks to it (default `http://127.0.0.1:9080/mcp`) and gives agents its own `e3d_*` tools and nothing else. The port itself belongs to Emulate3D and the service cannot guard it: see "The built-in MCP port" below. |
| Call forbidden upstream tools | No. `document_reset` is forbidden; the guard refuses it with `forbidden_upstream_tool` and `e3d_run action=reset` is the supported way. |
| Pass unknown arguments to a mutating tool | No. Unknown names are refused with `unknown_argument` and a suggestion before anything is written. |
| Create a new document with `e3d_document action=new` | No. `new` is always refused. Use `open_copy` on a template. |
| Overwrite the protected template | No. The name `mcp-base` is never written by `save_copy`, even with `overwrite`. |
| Lose unsaved AI work by opening another document | No. `open` and `open_copy` refuse with `unsaved_ai_changes` when the service itself wrote to the model since the document was opened and no `save_copy` covers it. Writes made outside the service (Emulate3D's own assistant, the built-in MCP used directly) are not seen. |
| Write a property and be told it worked without proof | No. Writes are verified by reading the value back; the reply says what was observed. |
| Point a tag server at a real controller | No. `e3d_tags` accepts only emulator targets: `builtintag://`, and `logixecho://` or `opc.tcp://` on `localhost` or `127.*`. Anything else gives `target_not_emulator`. Allowing real targets is an operator startup setting (`E3D_ALLOW_REAL_TARGETS=1`), never a tool argument. |
| Read data files anywhere | No. File arguments for views, parts, replay and textures resolve only inside fixed subfolders of the data folder (`E3D_DATA_DIR`). Absolute paths and `..` are refused before anything is read. Documents are saved as bare names in the Emulate3D demo folder. |
| Open a model from any path | Yes. `e3d_document action=open` takes any absolute `.demo3d` path, and `open_copy` takes an absolute template path. Both accept network (UNC) paths such as `\\host\share\model.demo3d`. The file only has to exist and end in `.demo3d`. See "Opening models" below. |

## The built-in MCP port

Emulate3D's built-in MCP server is Emulate3D's own listener (HTTP port 9080 by default), not part of e3d-mcp. When it
starts, Emulate3D warns that the web server may allow remote connections, and in our testing it answered requests from
another computer on the network. Anything that reaches that port directly gets the built-in tools, including
`modify_source_within_project`, which compiles C# into the model, and the bridge's `e3db_*` tools. None of the rules in
the table above apply there: `document_reset` is not refused, tag servers are not limited to emulators and nothing is
written to the audit log.

Keep that port off the network. Block inbound TCP 9080 in Windows Firewall, from an administrator PowerShell:

```powershell
New-NetFirewallRule -DisplayName "Block Emulate3D MCP from the network" -Direction Inbound -Protocol TCP -LocalPort 9080 -Action Block
```

Windows Firewall does not filter loopback traffic, so the service still reaches it on `127.0.0.1`.

## Opening models

`e3d_document action=open` and an absolute `open_copy` template are not confined to a folder. Two things follow:

- A `.demo3d` file can carry scripts that run inside Emulate3D, so opening a model is like running a program. Open only
  models you trust, and do not let an agent that reads untrusted text (web pages, email, files from other people)
  choose the path.
- A UNC path makes Windows sign in to the named host, which can expose the Windows user's credential hash to that
  host. Where that matters, block outbound SMB (TCP 445) to hosts you do not control.

A relative `open_copy` template stays inside `<Desktop>\e3ddemos`, and `..` is refused.

## Audit log

Every mutating call appends one JSON line to `audit.jsonl` in the state directory: `%LOCALAPPDATA%\e3d-mcp\audit.jsonl`
on Windows, `~/.e3d-mcp/audit.jsonl` elsewhere, or under `E3D_STATE_DIR` when set. The fields are:

| Field | Meaning |
|---|---|
| `ts` | UTC time, ISO 8601 with milliseconds |
| `tool` | The `e3d_*` tool |
| `target` | A name such as a visual, property or document, never a value |
| `outcome` | The result status (for example `ok`, `changed`, `noop`), `refused` or `read` |
| `code` | The typed error code, when there is one |
| `ms` | Duration in milliseconds |

Property values and tag values are never written to the log. If the log cannot be written the call still completes and
the failure is counted in the service status.

## Operating advice

- Keep the default loopback bind. If you must expose the service, set a long random `E3D_TOKEN` and put it behind a
  firewall; the token is the only authentication.
- Run it as an ordinary user, never as an administrator.
- Use Echo or other emulators for tag IO. Do not enable `E3D_ALLOW_REAL_TARGETS` on a machine that can reach a live machine.
- Block inbound TCP 9080 from the network (see "The built-in MCP port").
- Open only models you trust (see "Opening models").

## Reporting a vulnerability

Please report it privately. Use "Report a vulnerability" on the repository's Security tab (GitHub private vulnerability
reporting), or email `cgray@asqi.org`. Do not open a public issue or pull request for it. Include the version
(`e3d_health`), what you did and what you saw. We will answer as soon as we can and credit you if you wish.
