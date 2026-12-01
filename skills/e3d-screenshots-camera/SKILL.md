---
name: e3d-screenshots-camera
description: Take screenshots, move the camera, shoot a named series of views, save views, film a camera path, and read the log with e3d_observe and e3d_record. Use when you need to see the scene, point the camera, or capture pictures of the model.
---

# Screenshots and camera

`e3d_observe` looks at the scene and never changes the model. `e3d_record action=path` films a camera path and does run
the model.

## Steps

1. `e3d_status()`. The `state` section has the camera.
2. One picture: `e3d_observe(action="screenshot", width=1280, height=720)`. Read `{path, width, height, bytes,
   private_mb, view_restore}`. The image block that comes back is a 320-px thumbnail; the full PNG is the file at
   `path` on the Emulate3D machine (`Documents\e3d-mcp\shots\<ts>.png`).
3. Move the camera:
   - to a visual: `e3d_observe(action="view", focus="Line3")`
   - to a position: `e3d_observe(action="view", position="(10,8,10)", target="(0,0,0)")`. Metres, Y up.
4. Save a view for reuse: `e3d_observe(action="view_save", view_set="<set>", name="overview")`. It reads the current
   camera and writes it into `views/<set>.json` in the data folder.
5. A series of named views, either inline or from a view set:
   `e3d_observe(action="series", series="<folder>", views=[{"name": "top", "position": "(0,20,0)", "target": "(0,0,0)"},
   {"name": "line", "focus": "Line3"}], width=1280, height=720)` or
   `e3d_observe(action="series", series="<folder>", view_set="<set>")`. Add `max_mb=<n>` and `max_s=<n>` to stop early.
6. Read the series reply: `frames`, `memory {first, last, peak}`, `view_restore`, `stopped`, `elapsed_s`, `planned`. Frames
   are `e3d-mcp\shots\<series>\<NN>-<view name>.png`, and `sheet.png` beside them is the contact sheet.
7. A film along a camera path, which runs the model: `e3d_record(action="path", keyframes=[{"t": 0, "position":
   "(10,8,10)", "target": "(0,0,0)"}, {"t": 4, "position": "(0,8,15)", "target": "(0,0,0)"}], fps=8,
   series="<folder>", interpolation="catmull_rom")`.
8. The log: `e3d_observe(action="log", lines=100, filter="<regex>")`.

## Gotchas

- `view_restore` is `{ok, size, pre_size, shot_size, auto, window_client, toggles, toggle_ms, attempts, error}`. It says
  whether the view went back to its size from before the shot. `ok: false` is a warning that the view may be the wrong
  size or stale; `error` names both sizes. `toggles` is 0 normally: the main window is toggled only as a fallback when
  the size did not come back.
- The shot is saved on the Emulate3D machine. The full image is never returned, only the thumbnail and the path.
- `series` is a bare folder name. A `view_set` path outside the views folder, absolute or with `..`, gives
  `invalid_value`.
- A series stops cleanly with `stopped: "memory"` when a frame's `private_mb` is over `max_mb`, and `stopped: "time"`
  when `max_s` is over. The frames taken so far are kept. The camera is put back where it started.
- `path` needs `1/fps` to be a multiple of 1/32 s (`fps` 32, 16, 8, 4, 2 or 1) and allows at most 600 frames; otherwise
  `invalid_value` comes before anything runs. Frame k shows the model k/fps seconds after the start. The model stays
  advanced afterwards; reset it with `e3d_run(action="reset")` if you need time 0.
- `path` keyframe `t` values are model seconds from the path start, strictly increasing.
- Default width and height are 1280 by 720. Large sizes cost memory; watch `private_mb`.
- If you only need property values or tag state, use `e3d_get` or `e3d_tags`.

## Verify

- [ ] The reply has a `path` (or `frames`) and `bytes` above zero.
- [ ] `view_restore.ok` is true, or you reported the warning.
- [ ] For a series, `stopped` is empty and `frames` matches `planned`, or you reported why it stopped.
- [ ] You read the file on the Emulate3D machine, or you only claimed what the thumbnail and the reply show.
