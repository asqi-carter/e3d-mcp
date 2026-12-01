---
name: e3d-build-from-drawings
description: Turn a layout drawing, an I/O list and a Logix program (L5X or a live controller) into a tested Emulate3D model. Plan an equipment list where every item cites its drawing tag, I/O point and rung, build it with read-backs, bind each I/O point to the controller, and run the drawing's specs as tests against the real logic. Use when someone hands you drawings plus a PLC program and asks for a model, a virtual commissioning run or a coverage report.
---

# Build a tested model from drawings, an I/O list and the logic

Three sources, one rule: nothing goes into the model without a citation. A device needs a drawing tag; a binding
needs an I/O point the logic uses; a test needs a spec line on the drawing. Anything one-sided is a gap you report,
never something you invent.

Tools: a Logix MCP server for the logic (connect, find tags, read a routine's rungs, read and write tags, propose a
rung edit) and e3d-mcp (`e3d_status`, `e3d_find`, `e3d_build`, `e3d_set`, `e3d_get`, `e3d_tags`, `e3d_run`,
`e3d_observe`, `e3d_document`). Catalog items (conveyors, sources, deleters) come from the built-in Emulate3D tools
`list_all_catalog_items`, `add_catalog_item` and `get_detailed_visual_information`, because e3d-mcp builds primitives
only.

## Steps

### 1. Read the sources
1. Drawing: read its text layer (SVG text, or the PDF's text). Collect every tag (`C1`, `MTR_C1`, `PE_Outfeed`,
   `CP1`, `SL1`), the dimension line (scale), each `x = … m` callout, and the numbered notes. Spec lines (`SPEC-n`) are
   your tests.
2. I/O list: one row per point (`Tag, Type, Direction, Address, Device, Drawing_Ref, Location`).
3. Logic: connect the Logix MCP server to the controller (online, comm path `EmulateEthernet\<ip>`) or open the
   L5X/ACD offline. Find the tags, then read the routine's rungs. Note for every I/O tag the rungs that use it, and the
   presets of timers that a spec talks about (for example `Jam_Timer.PRE`).

### 2. Plan the equipment list (write it before you build)
For each item: `id`, `kind`, catalog item or `e3d_build` group, world location, and `cites {drawing, io, logic}`.
- Conveyors: one catalog belt per drawing conveyor, length and speed from the drawing, start at
  `origin + x_drawing`. Use a belt whose motor exposes `IsMotorOn` (SmartConveyors `Transport Belt Conveyor`) so a PLC
  output can drive it.
- Photo-eyes: the host belt's own `PE1` when the drawing puts it at the belt's discharge; otherwise a catalog PE at the
  callout.
- Source and sink from the drawing's flow notes (rate, carton size).
- Panels, stack lights and tag labels the catalog does not cover: one `e3d_build` parts list (`<group>__<name>`).
  Stack light lamps are `lamp` parts (a dark body plus a larger lit shell, wired at push time).
- Bindings: outputs (motors, lamps) PLC to model; inputs from sensors model to PLC. Operator pushbuttons are pressed
  with the Logix write tool, not bound.
- Gaps: I/O points not on the drawing, I/O points the logic never uses, logic tags that look like I/O but are not in
  the list. Report them; do not build around them.
Show the list as `Item | Drawing | I/O | Logic` before step 3.

### 3. Build with read-backs
1. `e3d_status()`; work in a copy: `e3d_document(action="open_copy", name="<copy name>")`, never `mcp-base`. Confirm
   the build area is empty with `e3d_find` or the bounds of what is there; pick an origin clear of it.
2. Add each catalog item, then set `WorldLocation`, rotation, `Length`, `MotorSpeed` with `e3d_set` (or
   `modify_visual` where `e3d_set` refuses a vector). Read every placement back with `e3d_get`; a belt is placed only
   when its start is within 1 cm of the plan.
3. Stack lights and panels: `e3d_build(action="check", parts={...})` with one `lamp` part per lamp (`radius`, `length`,
   `axis`, `color` for the lit colour), fix every problem, then `e3d_build(action="push", parts={...})`. Accept only
   `status: "ok"`.

### 4. Connect the I/O
1. `e3d_tags(action="servers")`. Create the server and point it at the emulator in one call:
   `e3d_tags(action="add", server="PLC1", address="logixecho://127.0.0.1/<Controller>/<Chassis>")` (127.0.0.1, never
   `localhost`; the service sets OperatingMode Scheduled and reads it back). Then
   `e3d_tags(action="connect", server="PLC1")` and accept only an observed `Connected`.
2. `e3d_tags(action="load", server="PLC1", tags=[...])` for the BOOL tags you will bind (TIMER, COUNTER and UDT tags
   are refused; read those with the Logix server).
3. `bind` each planned pair; every bind is re-read from the binding list, accept `bound: true`:
   - photo-eye: `e3d_tags(action="bind", server="PLC1", tag="<tag>", visual="<belt>.PE1", property="IsBlocked")`
   - motor: `e3d_tags(action="bind", server="PLC1", tag="<tag>", visual="<belt>", property="IsMotorOn")`
   - lamp: `e3d_tags(action="bind", server="PLC1", tag="<tag>", visual="<group>__<name>", property="Lit")`. A lamp
     defaults to `read_from_plc`, so the PLC drives it; the reply's `access` shows what was set.

### 5. Run the logic against the model and test
1. `e3d_run(action="reset")`. Press start with the Logix write tool (pulse true then false).
   `e3d_run(action="until", until="<belt>.IsMotorOn==true")` proves PLC to model; a counter rising in a Logix read
   proves model to PLC.
2. One test per spec line. Timing tests need ONE continuous Normal-mode run: the PLC times in real time, so the model
   must not pause between cause and effect. Example jam test: activate the outfeed stop blade, run
   `e3d_run(action="until", until="C4.IsMotorOn==false", mode="Normal", timeout_s=120)`, read the eye's `BlockedTime`
   with `e3d_get`, and compare `t1 - BlockedTime` to the spec.
3. Report each test as PASS or FAIL with the numbers and the rung or preset that decides it.

### 6. Fix through the logic, then rerun
A failed spec is fixed where the drawing says the behaviour lives: usually the logic. Propose the smallest rung or
preset change, show before and after, edit the program offline and download it only with the engineer's go-ahead, read
it back, then rerun the same test from a reset. Never edit the model to make a logic test pass.

### 7. Coverage report
Devices placed (with read-back), I/O points bound (bound / total, operator inputs listed apart), rungs exercised by a
test, specs PASS / FAIL, gaps. Save the model copy with `e3d_document(action="save_copy", name="<copy name>")` and
name the file.

## Gotchas

- `IsActivated` on a stop blade is written only while the model runs or right after a reset. Written while paused, the
  blade can look raised (`IsActivated True`, `BladeState Up`) while cartons pass under it; `e3d_set` and the reset
  reply carry `warnings` for this, so read them.
- A download drops the tag server connection: reconnect with `connect` and check `Connected` before the next run.
- A TON preset in the rung text does not change the tag's stored PRE: edit both, then read `Jam_Timer.PRE` back
  after the download.
- A SmartConveyor keeps its stop blade at the default offset when the belt is lengthened: move `StopBlade1` to the
  discharge and read it back.
- The Echo controller keeps scanning while the model is paused, so a carton parked on an eye between runs latches a
  jam. Clear latches (`Jam_Fault`, counters) through the logic before each test and start each timing test from
  empty. The model reset does not touch the PLC.
- A Logix write gate designates tags by name prefix, and an allowlist only narrows it. Set the site's operator-input
  prefix (for example `Cmd_`) in the gate's prefix setting and name pushbuttons to match; do not expect an allowlist
  to open other tags.
- `add_catalog_item` drops new items on top of existing ones, not at the origin; always set the location and read it
  back. `modify_visual` says "Success" even when it changed nothing; only a read-back counts.
- A bound property follows its tag: an `e3d_set` on it is overwritten on the next scan. Never call `document_reset`;
  use `e3d_run(action="reset")`.

## Verify

- [ ] Every equipment row has a drawing tag, and every bound row an I/O point and a rung.
- [ ] Every placement and binding was read back, not taken from the write reply.
- [ ] Each spec line has a test with numbers; a FAIL names the rung or preset.
- [ ] A fix changed the logic, was read back, and the same test passed from a reset.
- [ ] The coverage report lists gaps, even when there are none.
