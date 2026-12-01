---
name: e3d-replay-csv
description: Replay a recorded CSV window into the open model row by row, writing mapped signals to visual properties and verifying every step. Use when you need to drive the model with recorded data and see how it behaves.
---

# Replay a CSV into the model

`e3d_replay` reads a CSV and a mapping from the data folder (`E3D_DATA_DIR`), writes the mapped values each row, and
runs the model for the row's step.

## Steps

1. `e3d_status()`. Confirm a document is open.
2. Put the CSV at `replay/<file>.csv` in the data folder. Write the mapping as inline `mapping` or as
   `replay/<file>.json` (`mapping_file`): `{time_column, step_s (default 1), signals [{column, kind, targets
   [{visual, property}]}]}`. `kind` is `value`, `delta`, `rising` or `lookup`.
   - `value`: the cell times `scale` plus `offset` when it is a number, else the text.
   - `delta`: this row minus the previous one, then scale and offset.
   - `rising`: `when_true` (default true) if the cell grew since the previous row, else `when_false` (default false).
   - `lookup`: a `table` of cell text to value, with an optional `default`.
3. Check first, which writes nothing: `e3d_replay(action="check", csv="<file>.csv", mapping_file="<file>.json")`.
   Read the plan, `unused_columns`, and that every target resolved (exists, not read-only). Fix the mapping until it
   is clean.
4. Run a short window: `e3d_replay(action="run", csv="<file>.csv", mapping_file="<file>.json", reset=true,
   warmup_s=10, max_rows=20)`.
5. Read the reply: `{status, rows_done, next_row, model_t, writes, unverified, unmatched, unused_columns, frames,
   start_state, log}`.
6. Continue a long file with `start_row=<next_row>` from the previous reply. Do not pass `reset=true` again, or the
   continuation restarts the model.
7. To film it, add `frames_per_row=N`, `series="<folder>"`, and optionally `view="<set>/<name>"`. Frames land in
   `e3d-mcp\shots\<series>\<row>-<sub>.png`.

## Gotchas

- `reset=true` resets the model first, then applies the first row and runs `warmup_s` model seconds. That start is
  synthetic, not recorded history. `start_state` says in words which start you got.
- The run stops at `max_rows` (default 100), after `timeout_s` wall seconds (default 300), or on a bridge error.
  `next_row` is where to resume.
- Each substep is `step_s / max(frames_per_row, 1)` and must be a positive multiple of 1/32 s, or the call is refused
  with `invalid_value`.
- Frames need `series`. Without it `frames_per_row` has no place to write.
- Only changed targets are written each row, in one verified call. A lookup cell with no table entry appears in
  `unmatched` and writes nothing for that cell.
- `rows_done` counts rows processed, not rows that verified. Rows whose time or writes did not verify are in
  `unverified`; the per-row detail is in the JSONL file at `log`, never inline.
- A missing CSV or a path outside the `replay` folder is refused. Pass bare names.
- `view_restore` in the reply with `ok: false` is a warning about the view size, not a failed replay.

## Verify

- [ ] `check` ran clean before `run`.
- [ ] `rows_done` equals the number of rows you asked for, or `next_row` explains why not.
- [ ] `unverified` is empty, or each listed row is explained.
- [ ] `unmatched` is empty, or you accept those cells being skipped.
- [ ] `start_state` matches what you intended (reset and warmed up, or taken as found).
