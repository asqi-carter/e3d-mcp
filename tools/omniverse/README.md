# tools/omniverse

Offline tools for the USD that `e3d_record action=usd_export` writes. None of them talks to Emulate3D.

| Tool | Needs | Does |
|---|---|---|
| `unpack_textures.py RAW [--out DIR]` | Python standard library | Unzips the `tN.*` textures of a raw3d into `Materials/` beside the `.usd`. Nothing else in the archive is written. |
| `dress.py export.usd film.usda --camera "x,y,z;x,y,z" [--deactivate PREFIX]` | `pxr` (usd-core) | Writes a film layer that sublayers the export and adds a dome and a key light, a camera (position; target) and the export's time range. `--deactivate` switches off prims by name prefix (or path prefix when it starts with `/`). The export is never edited. |
| `render.py stage --camera PRIM --frames a-b --spp N --size WxH --out DIR [--mp4 F] [--dry-run]` | Omniverse Kit (+ ffmpeg for `--mp4`) | Renders frames `a` to `b` (inclusive) with RTX path tracing. Kit is imported only after the arguments are parsed, so `--dry-run` (the plan as JSON) and every argument error work without Kit. |

Typical run: `usd_export` -> `unpack_textures.py` (only if the export did not unzip them) -> `dress.py` -> `render.py`.

`usd_export` takes the bare name `start` returned (`line-run-40s`, optional `.raw3d`) or the full path, and by default
writes `<stem>\<stem>.usd` under the recordings folder, so each export has its own `Materials\` folder. When the service
has `pxr` and the export has time samples but `startTimeCode == endTimeCode`, the service authors both from the first and
last sample time and saves the file (reply `time_codes`, `time_codes_authored`); there is no step to set the range in Kit.
A range that is already set is left alone, and without `pxr` the reply has `time_codes: null` and a warning.

## Kit and usd-core never share a venv

Omniverse Kit ships its own `pxr` build. The `usd-core` wheel ships another. Two copies of the USD libraries in one
interpreter give import errors or crashes that point nowhere. So:

* `dress.py`, `unpack_textures.py`, the service's prim count (`pip install 'e3d-mcp[omniverse]'`) and the tests run in a
  venv built from `requirements-usd.txt` (usd-core, pytest). `make omniverse-test` builds it at
  `<main checkout>/.localfeed/venv-usd` and runs `tools/omniverse/tests`.
* `render.py` runs with the Kit Python (the Kit install's own interpreter). It needs no usd-core and imports nothing at
  the top level that Kit would provide.

Do not `pip install usd-core` into a Kit Python, and do not install Kit into `venv-usd`.

## Tests

`make omniverse-test`. A missing `pxr` FAILS the run (a test imports it plainly); nothing here skips.

## Pending bench verification

`render.py` calls Kit (`omni.usd`, `omni.kit.viewport.utility`, `/rtx/pathtracing/*` settings). That code has not run: the
build sandbox has no GPU and no Kit. Someone with Kit runs, on a dressed stage:

    <kit-python> tools/omniverse/render.py film.usda --camera /Film/Camera --frames 0-62 --spp 64 --size 1280x720 --out frames --mp4 film.mp4
