# Contributing to e3d-mcp

Thanks for helping. This page says what the tests prove, what they cannot prove, and how changes are organised.

## Which target to run

- `make test-public` runs on any machine with Python 3.11 or newer. It needs no Emulate3D, no .NET SDK and no
  reference assemblies. This is what the public CI workflow runs.
- `make test` is the full gate. It also compiles the bridge, so it needs the reference assemblies in `.localfeed/ref`
  and fails without them.

## What `make test` covers

`make test` runs three steps:

| Step | What it checks |
|---|---|
| `pytest` | `service/tests` against a fake upstream built from recorded replies (`service/tests/fixtures/upstream`). No Emulate3D is needed. It also holds text tests for the PowerShell scripts, the skills, the eval corpus and the release files. |
| `bridge-build` | Compiles `bridge/E3dBridge.cs` with `dotnet build` against the Emulate3D reference assemblies. You supply those assemblies in `.localfeed/ref` (see `.localfeed/README.md`). They belong to Rockwell Automation, are gitignored and are never redistributed. |
| `omniverse-test` | The tests of `tools/omniverse` in their own venv with `usd-core` (built once, needs the network the first time). |

## What `make test` cannot cover

It never talks to a live Emulate3D. A green `make test` does not show that the bridge runs inside the application,
that the UI scripts drive the real windows, or that a saved document reopens correctly.

A change to any of these needs a run of `ci/validate-win.ps1` (via `ci/win-validate.sh`; see `ci/README.md` for `E3D_HOST`, `E3D_CI_DIR` and `ci/local.env`) on a Windows host that has Emulate3D installed, and the
pull request must name that host type and the result:

- `bridge/` (the C# E3dBridge sources and project files)
- `service/document.py`
- `agent/*.ps1`

See `ci/README.md` for the gates. Do not write that a live run passed unless you ran it.

## Local development

```
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
make test-public PY=python          # Python tests, runs anywhere
make test PY=python                 # everything, needs the reference assemblies
make pytest PY=python               # Python tests only
python -m pytest service/tests/test_document.py -q -p no:cacheprovider   # one file
python ci/mcpcall.py e3d_health     # call a tool on a running service
```

`PY` defaults to a path used by the maintainers' CI image; override it as shown.

## Bigger changes

For a bigger change, open an issue first. Describe the change, the files it touches and the test plan, and wait for a
reply before you send a pull request. A review note (`REVIEW`) on the issue is welcome. Keep `make test` green after each
step.

## Style

- Typed errors: a failure is an `E3DError` with a stable `code`, a message and a hint. Do not return free text.
- Refuse before mutate: validate everything first. A refusal ends with "Nothing was written."
- One audit line per mutating call, with names and outcomes but never values.
- Verify writes by reading back; report what was observed, not what the upstream claimed.
- Add type hints and a docstring to every new public function, and a test for every new behaviour.
- Write plain sentences. Use neutral demo names. Do not put internal host names, LAN addresses or user names in any
  file; say "the Emulate3D box" or "the Windows host".
- Do not commit Emulate3D files, customer documents, recordings, USD files or binaries (`test_clean_room.py` guards this).
