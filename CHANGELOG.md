# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.1.0] - 2026-11-25

First public release.

### Added
- **Service and safety:** a Python MCP service over streamable HTTP with 15 `e3d_*` tools. Every failure is a typed
  error with a code, a message and a hint. A guard refuses a risky request before it changes anything, and the refusal
  says so. Each change leaves one line in an append-only audit log. `e3d_health` and `e3d_status` report the service,
  the document, the tag servers and the bridge in one call. The service listens on loopback by default and needs a
  token for any other bind. The unsaved-work gate counts the service's own writes since it opened the document, keeps that record
  across a service restart, and refuses to open another document while those changes are unsaved. Contract tests run
  against recorded upstream replies.
- **Bridge:** the C# E3dBridge and E3dBridgeRestart tools are compiled into the open document by `e3d_bridge ensure`.
  The install works in any document, is versioned and recovers the built-in web server. On top of it, `e3d_find` finds
  visuals by name, `e3d_get` reads properties in one call, `e3d_set` writes vectors and custom properties and checks
  each write by reading it back, and `e3d_run` runs, stops and resets the simulation and returns evidence of what
  happened.
- **Documents:** `e3d_document` saves a copy, opens a document or opens a copy without losing the agent's changes.
  Creating a new document is refused, and the base document `mcp-base` is protected from writes.
- **Build kit and scene:** `e3d_build` builds a group of boxes, cylinders, spheres, labels and lamps from a parts list,
  with `check`, `push`, `census` and `remove`. `e3d_scene` sets load types, the background, the floor and textures, and
  sizes a load so that it checks the load moves.
- **Tags and observe:** `e3d_tags` connects tag servers, lists, loads, binds, reads and forces tag values, reports the
  state it observed and accepts emulator targets only. `e3d_observe` takes screenshots, sets and saves views, tails the
  log and captures frame series. It restores the view afterwards and stops a series that runs past its time budget.
- **Replay:** `e3d_replay` plays a recorded CSV window into the model row by row and verifies each step.
- **Record and Omniverse:** `e3d_record` records a run to `.raw3d`, films a camera path and exports USD through the
  Omniverse connector, reading the result back. `tools/omniverse` unpacks textures, dresses a scene and renders it
  headless with Omniverse Kit.
- **P&ID builder:** the tool `e3d_pid` has 14 actions: `check`, `plan`, `push`, `verify`, `tagmap`, `solve`, `tune`,
  `apply`, `bind`, `loopcheck`, `record`, `rules`, `start` and `process`. It builds a P&ID into the model from one of
  two parts sources: `primitive` draws boxes and cylinders, and `tanks_and_pipes` uses the Tanks and Pipes package and
  adds the `start` and `process` actions. A process kit runs and adjusts the result: a parameter sidecar, a
  steady-state solver, loop tuning with FOPDT fits and PI gains, plant-wide property writes, batch tag binding with a
  loop check, trend capture to CSV and a rule checker that suggests a fix for each failure. Its input is the JSON
  knowledge graph written by Scott Duncan's open-source P&ID to Knowledge Graph skill,
  <https://github.com/ScottDuncanAI/PID-to-Knowledge-Graph> (MIT).
- **Agent and live validation:** `agent/install-e3d-mcp.ps1` installs the service and registers it to start at logon,
  `agent/start-e3d.ps1` starts Emulate3D with a document and installs the bridge, and `agent/e3d-agent.ps1` is a
  reusable agent driver. `ci/validate-win.ps1` runs the live validation on a Windows machine, started by
  `ci/win-validate.sh`. The host and directory come from `E3D_HOST` and `E3D_CI_DIR` in the environment or in an
  untracked `ci/local.env` (see `ci/local.env.example`), and `E3D_CI_RUNNER` names the runner for a CI system.
- **Skills and evals:** agent skills under `skills/` cover building from parts, drawings and P&IDs, safe documents,
  replay, running and measuring, screenshots, recording to Omniverse, test-first work and bridge troubleshooting. An
  eval corpus under `evals/` runs offline.
- **Release files:** `LICENSE` (MIT, with a disclaimer of affiliation), `NOTICE` with the third-party dependencies and
  their licences, `CONTRIBUTING.md`, `SECURITY.md`, `CODE_OF_CONDUCT.md`, bug report and feature request issue
  templates, and a GitHub Actions workflow that runs `make test-public` on Linux. `make test-public` runs the Python
  tests on any machine, without Emulate3D, the .NET SDK or the reference assemblies.
