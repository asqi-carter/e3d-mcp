---
name: e3d-record-omniverse
description: Record a model run to a raw3d file, export it to Omniverse USD through the Emulate3D connector, then unpack textures, dress and render it offline with tools/omniverse. Use when you need a USD of a run or a rendered film of it.
---

# Record a run and take it to Omniverse

Two halves: the service records and exports (`e3d_record`), then the offline tools in `tools/omniverse` dress and
render the USD. Nothing in the second half talks to Emulate3D.

## Steps

1. `e3d_status()`. Confirm a document is open.
2. Check the connector: `e3d_record(action="connector")`. It reports whether the Omniverse connector is installed and
   its version, and writes nothing. If it is missing, `e3d_record(action="connector_install")` returns only the plan;
   add `confirm=true` to install it after you have read the plan.
3. Reset the model: `e3d_run(action="reset")`.
4. Start recording: `e3d_record(action="start", name="line-run-40s")`. The reply has `{name, path, recording, model_t}`.
5. Run the model: `e3d_run(action="for", seconds=40, mode="Normal")`.
6. Stop: `e3d_record(action="stop")`. Read `{path, bytes, duration_s, entries, is_zip, model_t}`.
   `e3d_record(action="status")` says whether a recording is running.
7. Export to USD: `e3d_record(action="usd_export", raw="line-run-40s")`. Pass the bare name `start` returned. Optional:
   `usd="<name>.usd"`, `timeout_s`, `duration_s` (model seconds, to clamp the end of the range).
8. Read `{raw, usd, usd_bytes, textures, prim_count, time_codes, time_codes_source, time_codes_authored, duration_s,
   wall_ms}`.
9. Offline, from the repository root, using the Python of a venv built from `tools/omniverse/requirements-usd.txt`
   (usd-core):
   - `python tools/omniverse/unpack_textures.py <raw3d> --out <dir>\Materials` only if `textures` came back empty
   - `python tools/omniverse/dress.py <export>.usd film.usda --camera "x,y,z;x,y,z"` (add `--deactivate PREFIX` to hide prims)
10. Render with the Kit Python only: `<kit-python> tools/omniverse/render.py film.usda --camera /Film/Camera
    --frames 0-62 --spp 64 --size 1280x720 --out frames --mp4 film.mp4`. Use `--dry-run` first to see the plan as JSON.

## Gotchas

- `name` is a bare name: letters, digits, `.`, `_`, `-`, at most 64 characters. A path, `..`, an existing recording or
  a second `start` while one is running gives `invalid_value`. Recordings are never overwritten; use a new name.
- An empty file or one that is not a zip gives `status: "unverified"` from `stop`. Do not export it.
- `usd_export` runs on the app's UI thread. The app is busy until it finishes, about a minute per 44 s of recording.
  A timeout does not stop the export in the app.
- `raw` and `usd` must stay inside the recordings folder; `raw` ends in `.raw3d` and `usd` ends in `.usd`. An existing
  `usd` is never overwritten. The default is `<stem>\<stem>.usd`, so each export has its own `Materials\` folder.
- `prim_count` and `time_codes` are null, with a warning, when the service has no `pxr`. Install the `omniverse`
  extra (`pip install 'e3d-mcp[omniverse]'`) in the service environment to get them.
- `time_codes_authored: true` means the service set the range from the xform samples. A range already set is left alone.
- No connector gives `capability_missing`. A package feed that needs the store sign-in also gives
  `capability_missing`; no login is ever typed for you.
- Kit ships its own `pxr`. Never `pip install usd-core` into the Kit Python, and never install Kit into the usd-core venv.
  `render.py` runs in Kit Python only; `dress.py` and `unpack_textures.py` run in the usd-core venv.
- `render.py` has not run on a GPU in the build sandbox. Report its result only if you ran it.
- For a film of the model from a moving camera as PNG frames, use `e3d_record action=path` (see
  `e3d-screenshots-camera`), not a USD.

## Verify

- [ ] `connector` showed the connector installed.
- [ ] `stop` returned `is_zip: true`, a non-zero `bytes` and the expected `duration_s`.
- [ ] `usd_export` returned `usd_bytes` above zero, and `prim_count` and `time_codes` that are not null.
- [ ] `dress.py` wrote the film layer and `render.py --dry-run` printed a plan, before any full render.
