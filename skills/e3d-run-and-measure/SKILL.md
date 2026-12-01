---
name: e3d-run-and-measure
description: Reset the simulation, run it for a number of model seconds or until a condition holds, and measure throughput from a counter such as a sink's LoadsDeleted. Use when you need to advance the model, time an event, or turn a count into loads per second.
---

# Run the model and measure it

`e3d_run` advances model time and returns evidence. A counter read with `e3d_get` turns a run into a number.

## Steps

1. `e3d_status()`. Note the document and the model time in `state`.
2. Find the counter's owner: `e3d_find(name_contains="Sink")`. Use the exact `name` it returns.
3. Return to time 0: `e3d_run(action="reset")`.
4. Read the counter before the run: `e3d_get(visual="<sink>", properties=["LoadsDeleted"])`. The reply is
   `{LoadsDeleted: {value, type, read_only}}` and the value is text.
5. Run for a fixed time: `e3d_run(action="for", seconds=60, mode="Fast")`. `seconds` is above 0 and at most 600.
   Use `mode="Normal"` for real-time speed, `mode="Fast"` (the default) to run as fast as possible.
6. Read the counter again with the same `e3d_get`. Count = after minus before.
7. Throughput = count divided by model seconds, using `t1 - t0` from the run reply, not the wall time.
8. For event timing run to a condition: `e3d_run(action="until", until="Line3.PE1.IsBlocked==true", timeout_s=180)`.
   Other forms: `time>=30`, `visuals>=5`. Operators are `==`, `!=`, `>=`, `<=`, `>`, `<`. The model time at which it
   became true is `t1` in the reply.
9. `e3d_run(action="stop")` halts a run in progress.

## Gotchas

- Read the reply, not your plan: `{status, action, met, condition, observed, t0, t1, wall_ms, verified}`.
  For `until`, `met: false` means the timeout came first and the event did not happen.
- A custom property such as a sink's `LoadsDeleted` is read, and `e3d_get` marks it `custom: true`. The value is
  text with a type; convert it yourself before you subtract.
- A `reset` reply with `warnings` and `actuators` names a lift actuator (a stop blade) whose `IsActivated` and
  `BladeState` disagree, for example a blade left looking raised. Write `IsActivated` only while the model runs or
  after a reset; fix it, reset again and confirm the warnings are gone before you measure.
- A malformed condition gives `invalid_value` and nothing runs.
- `reset` returns the model to time 0. It is the only reset. Never call the built-in `document_reset`; the service
  refuses it.
- Model time stays where a run left it. Reset before each measurement so runs are comparable.
- `timeout_s` is wall seconds. A long `Normal` run needs a `timeout_s` above its model duration.
- Use a warm-up before measuring a steady rate: run for the warm-up, read the counter, then run the measured window.

## Verify

- [ ] The run reply has `verified: true` (and `met: true` for `until`).
- [ ] The counter was read before and after, with the same visual and property.
- [ ] Throughput used `t1 - t0` from the reply as the denominator.
- [ ] `document_reset` was not called.
