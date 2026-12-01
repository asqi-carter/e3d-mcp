---
name: e3d-build-from-pid
description: Turn a P&ID knowledge graph (pid-to-kg JSON) into a checked, planned and verified group of parts in a copy of the model, then match its instrument tags to a controller tag list and report what is unmatched. Use when someone hands you a P&ID graph and asks for a model of it, a layout preview or a tag match report.
---

# Build a model from a P&ID graph

The input is the JSON knowledge graph written by Scott Duncan's open-source P&ID to Knowledge Graph skill, https://github.com/ScottDuncanAI/PID-to-Knowledge-Graph (MIT).

One tool, `e3d_pid`, with fourteen actions: `check`, `plan`, `push`, `verify`, `tagmap` (build and match), then `solve`,
`tune`, `apply`, `bind`, `loopcheck`, `record` and `rules` (run, look, adjust), and `start` and `process` (Tanks and
Pipes only). Give the graph inline (`graph`) or as a
file in the `pid` folder of the data folder (`graph_file`); exactly one (`record`, `rules` and `apply` with `writes` need
none). `check`, `plan`, `verify`, `tagmap`, `solve`, `tune` and `rules` write nothing. `push`, `apply`, `bind`,
`loopcheck`, `record`, `start` and `process` change the model or run it. The steps below build and match; "Run, look, adjust" follows them.

## Steps

1. `e3d_status()`. Note the document and a healthy bridge.
2. Check the graph: `e3d_pid(action="check", graph_file="plant1.json")`. If `status` is `invalid`, stop and report every
   entry in `problems`; do not plan or push. Read `warnings` (they include the graph's own QA findings, `graph QA:
   error` or `warning`), `unmapped`, `logic_only` and `unpaired_connectors`, and pass them on.
3. Plan the layout: `e3d_pid(action="plan", graph_file="plant1.json")`. Report `placement` (how many nodes were placed by
   `bbox`, `parent`, `measures`, `flow` and `row`; the last two are fallbacks), `unmapped` kinds (drawn as placeholders),
   `logic_only` instruments (not built), `nudged` and `renamed` visuals, `bounds` and `parts_count`. Stop here if the
   user only wants a plan.
4. Never build in the base. `e3d_document(action="open_copy", name="pid-plant1")`, then `e3d_status()` to confirm the
   copy is open. If it is refused with `unsaved_ai_changes`, see `e3d-safe-documents`.
5. Push into the copy: `e3d_pid(action="push", graph_file="plant1.json")`. Use the same `parts_source`, `group` and
   `sheet_width_m` in every later call. A push deletes and rebuilds its group, so it can be repeated; add `replace=true`
   only when the user agrees to replace an existing group. Accept only `status: "ok"`; `unverified` or `partial` is a
   report, not a success.
6. Verify: `e3d_pid(action="verify", graph_file="plant1.json")`. It is read-only. Report `coverage` (built,
   placeholders, logic_only, not_built) and every id in `missing` and `misplaced`.
7. Match tags: `e3d_pid(action="tagmap", graph_file="plant1.json", plc_tags_file="plant1_tags.csv",
   tagmap_file="plant1_map.csv")`. `plc_tags` and `tagmap` can be inline text or lists instead; the tag map is optional.
   Report the unmatched lists: `unmatched_pid`, `unmatched_plc`, `ambiguous`, `conflicts`, `type_mismatch`,
   `tagmap_unused` and `logic_only`, with the `summary` counts. Nothing is bound; `bind` (below) applies the plan.

## Run, look, adjust

The order is: `solve`, `tune`, `push`, `apply`, `bind`, `loopcheck`, `record`, `rules`; then change the parameter sidecar
(the `params_file` in the `pid` folder) and `apply` again. Every change goes plant-wide in one call, never one unit at a
time. The sidecar is JSON (`e3d-process-params/1`: `fluid`, `nodes`, `boundaries`, `loops`).

1. Size offline: `e3d_pid(action="solve", graph_file="plant1.json", params_file="plant1_params.json")`. Read `flags`
   (`pump_cannot_deliver`, `tank_not_balanced`, `velocity_out_of_range`, `loop_no_authority`, `underdetermined`,
   `infeasible`); each names a node. Fix the sidecar or pass `design` (`setpoints`, `splits`, `sources`) and solve again.
   `params_out` is the sidecar with the solved valve openings, tank levels and pump speeds filled in.
2. Tune offline: `e3d_pid(action="tune", graph_file="plant1.json", params_file="plant1_params.json", loops=["LOOP:L-101"])`.
   Without `loops` every loop is tuned. Report `gains` (`kc`, `ti_s`) and the closed-loop `check` (`settled`,
   `overshoot_frac`, `oscillating`) per loop.
3. Push (step 5 above), then set the parameters in the model, plant-wide:
   `e3d_pid(action="apply", graph_file="plant1.json", params_file="plant1_params.json", property_map={"vessel": {"height_m": "Height"}}, dry_run=true)`.
   `property_map` is `{family: {field: property}}`; a field with no entry comes back in `unmapped_fields`, never guessed.
   Drop `dry_run` to write. For named visuals use `writes={"Tank1": {"Level": 1.5}}` instead of a sidecar.
4. Bind once: `e3d_pid(action="bind", graph_file="plant1.json", plc_tags_file="plant1_tags.csv", tagmap_file="plant1_map.csv", server="Echo1", address="logixecho://127.0.0.1/Ctl/Chassis")`.
   Missing signal properties are created, every planned pair is bound in one disconnect, load, bind, connect cycle and
   read back. Read `skipped` (each has a `code`), `not_bound` and the unmatched lists. A second `bind` reports
   `already_bound`. `address` is only for adding a server that does not exist, and only emulator targets are accepted.
5. Check the wiring: `e3d_pid(action="loopcheck", graph_file="plant1.json", plc_tags_file="plant1_tags.csv", tagmap_file="plant1_map.csv", server="Echo1")`.
   Each `to_plc` property gets a test value, the model runs one short step, every tag is read and the values are
   restored. Report each pair with `match: false` and its `error`.
6. Record one run with scripted events:
   `e3d_pid(action="record", spec={"name": "run1", "duration_s": 600, "sample_s": 0.5, "reset": true, "properties": [{"visual": "PID_plant1__TK-101", "property": "Level"}], "tags": [{"server": "Echo1", "tag": "LT_101_PV"}], "events": [{"t_s": 60, "kind": "set", "visual": "PID_plant1__FV-105", "property": "Opening", "value": 80, "label": "open FV-105"}]}, timeout_s=300)`.
   It writes `trends/run1.csv`. `sample_s` must be a binary fraction of a second, from 1/32 to 64 (`0.03125`, `0.25`,
   `0.5`, `1`, `2`); `0.1` is refused. `duration_s` is a multiple of `sample_s`. `status` is `ok` only when `complete` is
   true; `incomplete` means the wall `timeout_s` stopped it.
7. Read the rules: `e3d_pid(action="rules", trend_file="run1", rules=[{"id": "tank_band", "type": "level_band", "columns": ["PID_plant1__TK-101.Level"], "lo": 0.5, "hi": 2.5, "context": {"valve_column": "PID_plant1__FV-105.Opening"}}])`.
   `trend_csv` takes the CSV text inline instead. Every threshold comes from the user. Report `worst_offenders` and each
   failing rule's `suggestion`, then edit the sidecar and go back to `apply`.

**Gotchas for the loop**

- Size and tune offline first. `solve` and `tune` need no model and write nothing; a flagged plant is fixed in the
  sidecar before anything is pushed.
- Apply every change plant-wide in one `apply` call, so the model never sits half changed. Use `dry_run=true` first.
- Bind once, connect once. Do not bind pair by pair, and do not run `e3d_tags connect` between a `bind` and its
  `loopcheck`.
- Record one run with the scripted `events` rather than several hand-driven runs; the label of each event is on its row.
- Read the whole rule report and change every failing item at once, not the first one.
- The PLC owns the controller. The reference model's PI in `tune` is for offline checks only; enter the gains in the PLC
  program yourself, and do not expect `loopcheck` or `record` to prove a PLC tuning.
- `bind`, `loopcheck` and `record` need a live model; `record` may reset it. Do them in the `open_copy` document.

## Tanks and Pipes

With `parts_source="tanks_and_pipes"` the group is built from the Tanks and Pipes (T&P) package: real tanks, pumps,
pipes and meters that move fluid, not boxes. The primitive source is unchanged, and `start` and `process` refuse there
with `invalid_value`. Use the same `parts_source`, `group` and `params_file` in every call.

The order is: `solve`, `push`, `process`, `bind`, `start`, `record` (with `reset: false`), `rules`.

1. `solve` as above, then `check` or `plan` with the sidecar. They add `catalog`, `connections`, `unconnectable`,
   `size_writes` and `duty_writes` and write nothing. Stop on anything in `unconnectable`.
2. Push into the copy: `e3d_pid(action="push", graph_file="plant1.json", params_file="plant1_params.json", parts_source="tanks_and_pipes", max_new_visuals=800)`.
   It adds the parts, connects the pipes one pair per call, sizes them and sets each pump's duty. `max_new_visuals`
   is a count guard (default 800); `status: "runaway"` means more visuals appeared than allowed, so stop and report.
   `verify` takes the same arguments and reads back; it routes to the same source.
3. Install the process script: `e3d_pid(action="process", graph_file="plant1.json", params_file="plant1_params.json", parts_source="tanks_and_pipes", plc_tags_file="plant1_tags.csv", tagmap_file="plant1_map.csv", process_options={"dt_s": 0.5, "zones": {"R-201": 2}})`.
   It adds a `process_host` script that runs the pH and lime model, with a mirror for each scaled signal. A config
   problem is `invalid_value` with the list in `state.problems`, and nothing is written.
4. `bind` and `loopcheck` as above. A scaled signal (a flow in m3/h, a speed in percent) binds to its mirror property
   (`Flow_PLC`, or `Speed` copied to `TargetFlow`), not the native SI one. Read `scale`, `native_property` and `mirror` on
   each pair.
5. Start the flow: `e3d_pid(action="start", graph_file="plant1.json", params_file="plant1_params.json", parts_source="tanks_and_pipes")`.
   It resets the model and runs the start sequence; report each step's `verified`.
6. Record with `"reset": false` in the `spec`, so the run keeps the started state, then read the `rules`.
   A `record` with `"reset": true` also works here: it needs the graph and the sidecar, runs `start` after the reset and
   records only when `start` is `ok` (else `recorded: false` and the `start` result):
   `e3d_pid(action="record", graph_file="plant1.json", params_file="plant1_params.json", parts_source="tanks_and_pipes", spec={"name": "run1", "duration_s": 600, "sample_s": 0.5, "reset": true, "properties": [{"visual": "PID_plant1__TK-101", "property": "Level", "column": "tk101_level"}]})`.

**Gotchas for Tanks and Pipes**

- The T&P package version matters. The wrong install can pull in a beta framework; clean up in the Package Manager
  before client work. `push` is refused with `invalid_value` when the package is not loaded.
- Values go into T&P in SI units only (m, m3/s, Pa). Percent and m3/h live on the mirror properties.
- Connect only in the reset state, one pair per call. Only direct pipes are built; a node with no direct pipe is in
  `unconnectable`.
- Mount pumps low, so they sit below the tank outlet and stay primed. `mounts` in the `push` result lists each one.
- `start` must follow every reset. A `record` with `reset: true` drops the started state; use `reset: false` after
  `start`.
- A Flow Source whose sidecar flow is 0 is left inactive by `start` and named in `skipped` (it refuses `Active` at flow 0).
  Give it a flow in the sidecar if it should run.
- A UDT member tag (a path such as `P_101.RunCmd`) binds directly: a member of a listed base tag counts as present, so
  there is no need to list or create the member.
- `process_options.c0` (`{tank id: number}`, in the unit of the inflow `conc`) sets the start concentration of a tracked
  tank; without it every reset is a cold start.
- `e3d_document save` keeps the build in the copy. A reset does not remove the parts, but it stops the flow.

## Gotchas

- Drawing positions are not a plant layout. Nodes sit where the drawing puts them, sheets left to right, with flow order
  only as a fallback; the model is a diagram in space, not a plant arrangement.
- Off-page runs are drawn high, above the sheet, so they are visible; do not read their height as an elevation.
- Logic-only instruments (a controller in the PLC, DCS or a panel) are not built. They appear in `logic_only`, not in
  `coverage.built`.
- A placeholder means the kind has no part yet. It is a box in family `placeholder`, listed in `unmapped`; it is not an
  error, and it is not the real equipment.
- An ambiguous tag is never guessed. Two PLC tags that fit one P&ID tag land in `ambiguous`; add a row to the tag map
  (`pid_tag,plc_tag,signal`) and run `tagmap` again. A tag map row beats the automatic name rules.
- `tagmap` returns a bind plan and writes no property; the properties it names may not exist yet (`property_exists`).
  Use `bind` to create them and bind every pair in one cycle; use `e3d_tags` only for a single tag by hand.
- `push` refuses with `invalid_value` when `check` has problems, and writes nothing. A file name outside the `pid` folder
  (absolute, or with `..`) is `invalid_value` too.
- `e3d_pid` is not `e3d_build`. For a hand-made list of primitives use `e3d-build-from-parts`.

## Verify

- [ ] `check` returned `status: "ok"`, or the problems were reported and nothing was pushed.
- [ ] The report names the placement fallbacks, the unmapped kinds, the nudges and the logic-only instruments.
- [ ] The push went into an `open_copy` document, never the base, and returned `status: "ok"`.
- [ ] `verify` ran with the same graph and group, and `missing` and `misplaced` are reported (empty or not).
- [ ] The unmatched lists from `tagmap` are in the answer, and no tag was said to be bound before `bind` returned `ok`.
- [ ] `solve` flags and `tune` gains came before the push, and `apply` was a `dry_run` first and one call after.
- [ ] `bind` and `loopcheck` results are reported pair by pair; `record` was `complete` and `rules` was read in full.
- [ ] For Tanks and Pipes: `unconnectable` was empty or reported, `start` ran after the last reset, and `record` used `reset: false`.
