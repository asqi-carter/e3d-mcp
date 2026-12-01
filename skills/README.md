# skills

Agent skills for the e3d-mcp tools. Each folder holds one `SKILL.md`; the `name` equals the folder.

- `e3d-build-from-parts`: build, census and remove a group of primitives from a parts list with `e3d_build`.
- `e3d-build-from-drawings`: turn a drawing, an I/O list and a Logix program into a bound, tested model with a coverage report, using `e3d_build`, `e3d_tags` and `e3d_run`.
- `e3d-build-from-pid`: check, plan, push into a copy and verify a P&ID graph, match its tags, then size, tune, apply, bind, loopcheck, record and rule-check it plant-wide, with `e3d_pid`.
- `e3d-run-and-measure`: reset, run for seconds or until a condition, and measure throughput from a counter with `e3d_run` and `e3d_get`.
- `e3d-test-first`: prove a model change red then green with `e3d_run until` as the assertion.
- `e3d-replay-csv`: drive the model from a recorded CSV, row by row, with `e3d_replay`.
- `e3d-record-omniverse`: record a run to raw3d, export USD with `e3d_record`, then dress and render with `tools/omniverse`.
- `e3d-screenshots-camera`: screenshots, camera moves, view series and camera-path films with `e3d_observe` and `e3d_record`.
- `e3d-safe-documents`: save a copy, open a copy, and clear the unsaved-changes gate with `e3d_document`.
- `e3d-troubleshoot-bridge`: diagnose `bridge_missing`, `bridge_outdated`, `bridge_compile_failed` and `upstream_down` with `e3d_health`, `e3d_status` and `e3d_bridge`.
