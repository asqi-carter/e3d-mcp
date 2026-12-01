---
name: e3d-test-first
description: Change a model test-first. Write the condition that must hold, run it and see it fail, make the change, then run it again and see it pass, with read-backs as evidence. Use when you need to prove a model change did what you meant, or to define done before you edit.
---

# Test first with `e3d_run until`

The assertion is a condition passed to `e3d_run`. The reply's `met` field is red (`false`) or green (`true`).

## Steps

1. `e3d_status()`. Confirm the document and that `warnings` is empty.
2. Write the condition first, for example `Line3.PE1.IsBlocked==true` or `visuals>=5`. Operators: `==`, `!=`, `>=`,
   `<=`, `>`, `<`.
3. Start from a known state: `e3d_run(action="reset")`.
4. Red: `e3d_run(action="until", until="<condition>", timeout_s=30)`. Expect `met: false`. If it is already
   `met: true`, the test proves nothing; tighten the condition.
5. Make the change with the specific tool:
   - one visual: `e3d_set(visual="<name>", properties={"Speed": "1.5"})`; try `dry_run=true` first
   - a group of parts: `e3d_build(action="push", parts={...})` (see `e3d-build-from-parts`)
6. Read back what you changed: `e3d_get(visual="<name>", properties=["Speed"])`. `e3d_set` also reports `verified`
   per property.
7. Green: `e3d_run(action="reset")`, then the same `e3d_run(action="until", until="<condition>", timeout_s=30)`.
   Expect `met: true`.
8. Report the red reply, the change and the green reply.

## Gotchas

- `run_scripted_tests` is not exposed as a tool. The service calls the built-in `run_scripted_tests` only to restart
  the web server while it installs the bridge (`e3d_bridge ensure`). Scripted NUnit tests in the document cannot be run
  from here, so do not promise them; use `e3d_run until` and read-backs as the test.
- Do not run `e3d_bridge ensure` with `run_document_tests=true` to run the document's tests as a trick; it exists only
  for the bridge install and runs every scripted test in the document.
- The same `timeout_s` must apply to the red and green runs, or the two are not comparable.
- Reset before each run. Model time carries over, and `time>=` conditions are already true late in a run.
- A malformed condition gives `invalid_value` and nothing runs. That is not a red result.
- `met: false` can also mean the timeout was too short. Raise `timeout_s` once before you conclude the model is wrong.
- A write that did not read back (`status` is not `ok`) means the change did not happen; do not run green on it.

## Verify

- [ ] The condition was written before the change.
- [ ] The first run returned `met: false`.
- [ ] The change was verified by `e3d_set` `verified` or an `e3d_get` read-back.
- [ ] The second run, from a reset, returned `met: true`.
