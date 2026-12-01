---
name: e3d-build-from-parts
description: Build a group of boxes, cylinders, spheres and text labels in the open Emulate3D model from a parts list, check the result with a census, and rebuild or remove it. Use when you need to create many primitives at once (a guard frame, a stack light, a label) or to inspect or remove such a group.
---

# Build a model group from a parts list

`e3d_build` turns one parts list into a group of visuals and reads a census back to prove it. One visual to move or
tune is a job for `e3d_set`, not this skill.

## Steps

1. `e3d_status()`. Confirm a document is open and `warnings` is empty.
2. Write the parts list. Shape: `{group, parent?, origin [x,y,z], materials {name: {color [r,g,b], reflectivity,
   luminosity, transparency}}, parts [...]}`. Each part is `{kind, name, at [x,y,z], rot [pitch,yaw,roll]?, material?,
   visible?}` plus the kind's fields: box `size [x,y,z]`; cylinder `radius`, `length`, `axis` (`y`, `x` or `z`); sphere
   `radius`; text `text`, `height`, `billboard`; lamp `radius`, `length`, `axis`, `color [r,g,b]` (the lit colour) and
   optional `dark [r,g,b]`. Units are metres. X is east, Y is up, Z is north. A part's world
   location is `origin + at`.
3. Validate without writing: `e3d_build(action="check", parts={...})`. For a long list save it as
   `parts/<file>.json` in the data folder (`E3D_DATA_DIR`) and call `e3d_build(action="check", parts_file="<file>.json")`.
   Read `counts` by kind, the bounds and `problems`. Fix every problem and check again.
4. Build: `e3d_build(action="push", parts={...})` or `e3d_build(action="push", parts_file="<file>.json")`. Pass
   `group="<name>"` to override the list's group name. Pass `replace=true` only when the group already holds children
   this tool did not create and you mean to delete them.
5. Read the reply: `{status, group, parts, batches, wall_ms, missing, misplaced, orphans}`. Accept only `status: "ok"`.
6. Inspect later with `e3d_build(action="census", group="<name>")`. It returns `{group, exists, id, children, foreign,
   orphans}` and changes nothing.
7. Change the design by editing the list and running `push` again. Remove the group with
   `e3d_build(action="remove", group="<name>")`.

## Gotchas

- Part names become `<group>__<name>`. A duplicate name, an unknown kind, field or material, a non-finite number or an
  empty list is refused with `invalid_value`, which lists every problem.
- A `lamp` is a dark body `<group>__<name>` plus a larger, luminous, hidden shell `<group>__<name>_lit`; `push` wires
  the two with the bridge. It counts once in `counts`. Bind its `Lit` property to a PLC output with
  `e3d_tags(action="bind", server="PLC1", tag="<tag>", visual="<group>__<name>", property="Lit")`; it defaults to
  `read_from_plc`, so the lamp lights when the tag is true. `Visible` and `Color` are not bindable; do not bind them.
- Physics is off on every part. Parts are scenery, not loads that collide.
- `push` is a full rebuild: it deletes the group and builds it again, so a second identical push gives the same census.
- `status` is `ok` only when every part sits under the group within 1 mm of its world location and nothing named
  `<group>__*` is left elsewhere. Anything missing or misplaced makes it `unverified`; do not report that as done.
- If the group already has children whose names do not start with `<group>__`, `push` and `remove` refuse unless
  `replace=true`, which deletes the group with everything in it.
- `push` creates hidden `E3D_BuildKit_*` templates, parked below the floor, the first time. They are expected.
- `parts_file` is a bare file name inside the `parts` folder of the data folder; other paths are refused.
- A bridge that is missing or outdated gives `bridge_missing` or `bridge_outdated`; see `e3d-troubleshoot-bridge`.

## Verify

- [ ] `check` returned no `problems` before `push`.
- [ ] `push` returned `status: "ok"` with empty `missing`, `misplaced` and `orphans`.
- [ ] `census` shows the expected number of `children` and an empty `foreign` list.
- [ ] A second `push` of the same list gives the same census.
