"""FastMCP app exposing the e3d-mcp tools."""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Union

from mcp.server.fastmcp import FastMCP, Image

from service import __version__, bridge as bridge_mod, build as build_mod, core, document as document_mod, film as film_mod, observe as observe_mod, pid as pid_mod, replay as replay_mod, scene as scene_mod, tags as tags_mod
from service.audit import AuditLog
from service.config import Config
from service.errors import E3DError
from service.upstream import Upstream, UpstreamResult

INSTRUCTIONS = """\
Drive Rockwell Emulate3D through verified, evidence-returning tools.
1. Call e3d_status first: it reports capabilities, document contents,
   tag servers and the live bridge state in one call.
2. Act with the specific tool for the job.
3. Verify from the evidence the tool returns (read-back values, state);
   do not assume a write worked.
Check `warnings` in every status result: a failed section is reported there
rather than failing the call. Use e3d_health to diagnose connectivity.
"""


def _failure(section: str, exc: Exception) -> str:
    return f"{section}: {exc}"


def _call_section(
    upstream: Upstream, tool: str, warnings: List[str]
) -> Optional[UpstreamResult]:
    """Call ``tool``; on any failure append a warning and return None."""
    try:
        res = upstream.call(tool, {})
    except E3DError as exc:
        warnings.append(_failure(tool, exc))
        return None
    if not res.ok:
        warnings.append(f"{tool}: {res.error_message}")
        return None
    return res


def health(upstream: Upstream, service_version: str = __version__) -> Dict[str, Any]:
    """Probe the upstream and return the ``e3d_health`` payload."""
    try:
        upstream.ensure_initialized()
        info: Optional[Dict[str, Any]] = dict(upstream.server_info)
        tool_count: Optional[int] = len(upstream.list_tools())
    except E3DError:
        if upstream.server_info:
            info, tool_count = dict(upstream.server_info), None
        else:
            info, tool_count = None, None
    return core.build_health(service_version, upstream.url, info, tool_count)


def status(upstream: Upstream) -> Dict[str, Any]:
    """Collect the ``e3d_status`` payload; failing sections become ``warnings``."""
    warnings: List[str] = []
    out: Dict[str, Any] = {
        "capabilities": None,
        "document": None,
        "servers": None,
        "state": None,
        "warnings": warnings,
    }
    res = _call_section(upstream, "get_capabilities", warnings)
    if res is not None:
        out["capabilities"] = core.parse_capabilities(str(res.value))
    res = _call_section(upstream, "enumerate_document", warnings)
    if res is not None:
        try:
            out["document"] = core.summarise_visuals(res.value)
        except ValueError as exc:
            warnings.append(_failure("enumerate_document", exc))
    res = _call_section(upstream, "list_servers", warnings)
    if res is not None:
        out["servers"] = core.parse_servers(str(res.value))
    try:
        state = core._call_bridge(upstream, "e3db_status", {}, "document")
        if isinstance(state, dict):
            out["state"] = state
        else:
            warnings.append("e3db_status: unexpected reply (not a JSON object)")
    except E3DError as exc:
        warnings.append(_failure("e3db_status", exc))
    return out


def _enveloped(fn: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    """Run ``fn``; a typed refusal becomes ``{"status": "error", code, message, hint, ...}``."""
    try:
        return fn()
    except E3DError as exc:
        return {"status": "error", **exc.to_dict()}


def build_app(config: Optional[Config] = None, upstream: Optional[Upstream] = None) -> FastMCP:
    """Build the FastMCP app. ``upstream`` may be injected (tests use a fake)."""
    config = config or Config.from_env()
    up = upstream or Upstream(config.upstream_url)
    audit = AuditLog(config.state_dir)
    doc_state = document_mod.DocumentState(config.state_dir)
    app = FastMCP("e3d-mcp", instructions=INSTRUCTIONS)

    @app.tool()
    def e3d_bridge(action: str, run_document_tests: bool = False) -> dict:
        """Check or install the in-app E3dBridge tools that the other e3d_* tools depend on.

        action: status | ensure.
        status reports {bridge_version, features}, or refuses with bridge_missing / bridge_outdated.
        ensure does nothing when status is ok. Otherwise it injects the bundled bridge source into the open
        document and compiles it. Any compile error gives bridge_compile_failed with the first 10 errors and the
        web server is NOT restarted (a restart after a failed compile drops all custom tools). On a clean compile it
        restarts the MCP server through the old bridge, or, when there is no bridge yet, restarts it through a
        scripted test (below) or else tells you to restart the web server via Web Configuration -> Stop/Start; then it waits up to 30 s for e3db_health.
        With no bridge there is no tool to restart the server, so ensure also compiles E3dBridgeRestart, a script
        project with one test, and runs it through run_scripted_tests to restart the web server. That runs every
        scripted test in the document, so ensure only does it when the document's other script projects (Type
        Project) are just the bridge's own; otherwise it falls back to the manual restart and names them.
        run_document_tests=True lets ensure run every scripted test in the open document anyway. Set it only when
        you have checked that those tests are safe to run (they may change the model, take long, or restart things
        themselves); the default False keeps them from running as a side effect of installing the bridge.
        e3d_bridge calls are not counted as document writes by the open/open_copy gate (see e3d_document): installing
        the bridge does not make the document unsaved AI work. The bridge (0.11.0) also reports process_started_utc
        in e3d_status, which the gate uses as the earliest time the service could have written to the running app.
        The result and error state say restart: "scripted_test" or "manual", and list blocking_projects.
        Installing the bridge does not count as unsaved AI work: on a document that had none before, open and
        open_copy stay allowed afterwards. A document that already had unsaved AI changes stays blocked.
        Use this when e3d_status or another tool reports bridge_missing or bridge_outdated, or after opening a document.
        Do NOT use this when you only need document or scene state; call e3d_status instead.
        """
        return _enveloped(lambda: bridge_mod.run_bridge(up, audit, doc_state, action, run_document_tests))

    @app.tool()
    def e3d_build(
        action: str,
        parts: Optional[Dict[str, Any]] = None,
        parts_file: Optional[str] = None,
        group: Optional[str] = None,
        replace: bool = False,
    ) -> dict:
        """Build a group of boxes, cylinders, spheres, lamps and text labels in the open model from a parts list, and verify it.

        action: check(parts | parts_file) | push(parts | parts_file, replace?) | census(group) | remove(group).
        The parts list is {group, parent?, origin [x,y,z], materials {name: {color [r,g,b], reflectivity, luminosity,
        transparency}}, parts [{kind box|cylinder|sphere|text|lamp, name, at [x,y,z], rot [pitch,yaw,roll]?, material?, visible?}
        + box size [x,y,z]; cylinder radius, length, axis y|x|z; sphere radius; text text, height, billboard; lamp radius, length, axis y|x|z, color [r,g,b] (lit colour),
        dark [r,g,b]? (default dark grey)]}. Metres, x east,
        y up, z north; world location = origin + at; part names become <group>__<name>; physics is off on every part.
        Give the list inline as parts, or parts_file = a file name in the parts folder of the data folder (E3D_DATA_DIR,
        parts/<file>.json). group on check or push replaces the list's group name.
        check validates only and returns counts by kind, bounds and problems; it writes nothing. A duplicate name, an unknown
        kind, field or material, a non-finite number or an empty list is refused with invalid_value listing every problem.
        push validates, finds or creates the hidden E3D_BuildKit_* templates (from the _e3d_Basics catalog, parked below the
        floor), then deletes the group and rebuilds it with copy_visual in batches of sixty, reads a census back, and returns
        {status, group, parts, batches, wall_ms, missing, misplaced, orphans}. status is ok only when every part is under
        the group within 1 mm of its world location and nothing named <group>__* is left elsewhere; otherwise unverified.
        If the group already has children this tool did not create (names not starting <group>__) push refuses with
        invalid_value unless replace=True, which deletes the group with everything in it. Push is a full rebuild: run it
        twice and the census is the same.
        A lamp part expands to two cylinders: <group>__<name> (the body, dark material) and <group>__<name>_lit (slightly larger,
        lit material with luminosity, Visible false); check reports both names under lamps and counts the lamp once, and bounds
        use the lit size. After the census verifies the primitives, push calls e3db_lamp_wire(visual=<group>__<name>,
        lit=<group>__<name>_lit) for each lamp and returns lamps [{name, lit, property: 'Lit', hook, verified}]; a wire failure
        makes status partial and puts the bridge error in errors. To drive a lamp from the PLC, bind <group>__<name>.Lit
        with e3d_tags bind: a custom property such as Lit defaults to read_from_plc, so the PLC value switches the lit shell.
        census returns {group, exists, id, children [{name,type,location}], foreign, orphans} and changes nothing. remove deletes
        a group with no foreign children (else refuses; replace=True overrides) and verifies it is gone.
        Use this when you need to create or rebuild many primitives at once (a guard frame, a stack light, a label), or to inspect or remove such a group.
        Do NOT use this when you only need to move or set properties on one existing visual; call e3d_set instead.
        """
        return _enveloped(lambda: build_mod.run_build(up, audit, config, action, parts, parts_file, group, replace))

    @app.tool()
    def e3d_document(
        action: str,
        name: Optional[str] = None,
        path: Optional[str] = None,
        overwrite: bool = False,
        template: Optional[str] = None,
    ) -> dict:
        """Save a copy of the open document, open another one, or open a copy of the template, without losing AI changes.

        action: save_copy (needs name) | save | open (needs path) | open_copy (needs name; optional template) | new.
        open_copy copies the template (absolute path, or a name/path relative to <Desktop>\\e3ddemos with no "..", .demo3d added when missing; default <Desktop>\\e3ddemos\\e3d-ci-base.demo3d) to
        <Desktop>\\e3ddemos\\<name>.demo3d and opens the copy. It refuses an existing target unless overwrite=True
        and always refuses 'mcp-base'. Web Configuration is stored per document, so the copy keeps the web server.
        new is always refused with invalid_value (a new document has MCP off, HTTPS and the server stopped);
        use open_copy instead.
        save_copy writes <Desktop>\\e3ddemos\\<name>.demo3d. name is a bare file name: a path separator or '..'
        gives invalid_value, 'mcp-base' is always refused (even with overwrite=True), and an existing file is
        never replaced unless overwrite=True.
        save writes the open document to its own file; refused for the base documents and for a document never saved
        (use save_copy then). It takes no arguments beyond action, and counts as a save for the open/open_copy gate.
        AIModified is stored in the file (<AiModified>1</AiModified> in Model.xml), so a document saved after AI work
        opens with it set and needs a save_copy before open/open_copy. needs_save is reported by e3d_status but not
        used for this gate (an AI property write can leave NeedsSave false).
        A document that holds AIModified only because it was loaded from a file (a saved copy, or a fresh open_copy) is
        also let through when the audit log shows no write by this service since the document was opened (e3d_bridge
        calls do not count): the service records the open in <state_dir>/document-session.json and compares it with
        the app's process_started_utc from e3d_status. If the process start is unknown (bridge older than 0.11.0) or
        the audit log cannot be read, the gate refuses.
        open and open_copy replace the document and refuse with unsaved_ai_changes while the open document has
        unsaved AI changes, unless a save_copy succeeded after the last change (the record survives a service restart for the same document). After a successful open or
        open_copy the service runs e3d_bridge ensure, because the in-app tools live in the document and are lost
        on open (the bridge restarts the web server 1.5 s after the open and the service waits up to 30 s for it); if the
        server is still unreachable the result warns that the web server stopped after the open and names the
        start-e3d -Document <name>.demo3d -RestartServer command.
        Returns the evidence from the bridge (path, bytes, document, bridge).
        Use this when you need to preserve work to a named copy, or switch to another model or a fresh copy of the template.
        Do NOT use this when you only need document contents; call e3d_status instead.
        """
        return _enveloped(lambda: document_mod.run_document(up, audit, doc_state, action, name, path, overwrite, template))

    @app.tool()
    def e3d_find(name_contains: str, limit: int = core.DEFAULT_FIND_LIMIT, cursor: Optional[str] = None) -> dict:
        """Find visuals whose name contains a substring (case-insensitive), paged.

        Returns matches [{name, id, location}], total, truncated and next_cursor; pass
        next_cursor back as cursor for the next page.
        Use this when you need the exact name of a visual before e3d_get or e3d_set.
        Do NOT use this when you already know the exact visual name or need property values.
        """
        return _enveloped(lambda: core.find_visuals(up, name_contains, limit, cursor))

    @app.tool()
    def e3d_get(visual: str, properties: List[str]) -> dict:
        """Read named properties of one visual: {prop: {value, type, read_only}} in one bridge call.

        A custom property or an aspect property is reported with custom: true or aspect: <type>. A name the bridge
        does not know is read through the built-in get_property and returned with source: "upstream" and read_only
        null; if that fails too it gives unknown_property with did_you_mean. e3d_set never falls back.
        Use this when you need current property values or to check a property is writable.
        Do NOT use this when you want to change a value; call e3d_set instead.
        """
        return _enveloped(lambda: core.get_props(up, visual, properties))

    @app.tool()
    def e3d_health() -> dict:
        """Service and upstream connectivity: versions, URL, reachability, tool count.

        Use this when diagnosing connectivity or version mismatches with the upstream.
        Do NOT use this when you need document or scene state; call e3d_status instead.
        """
        return health(up)

    @app.tool()
    def e3d_observe(
        action: str,
        width: int = observe_mod.DEFAULT_WIDTH,
        height: int = observe_mod.DEFAULT_HEIGHT,
        camera: Optional[str] = None,
        focus: Optional[str] = None,
        position: Optional[str] = None,
        target: Optional[str] = None,
        lines: int = observe_mod.DEFAULT_LOG_LINES,
        filter: Optional[str] = None,
        views: Optional[List[Dict[str, Any]]] = None,
        view_set: Optional[str] = None,
        series: Optional[str] = None,
        max_mb: Optional[float] = None,
        name: Optional[str] = None,
        max_s: Optional[float] = None,
    ) -> Any:
        """Look at the scene without changing it: screenshot, camera move, log tail, frame series, saved views.

        action: screenshot(width=1280, height=720, camera?) | view(focus | position, target) | log(lines=100, filter?)
        | series(views | view_set, series, width, height, max_mb?) | view_save(view_set, name).
        screenshot saves the full PNG to a file on the Emulate3D machine (Documents\\e3d-mcp\\shots\\<ts>.png) and returns
        {path, width, height, bytes, private_mb, view_restore} plus a 320-px-wide thumbnail image block; the full image is
        never returned. view_restore {ok, size, pre_size, shot_size, auto, window_client, toggles, toggle_ms, attempts, error} says whether the view
        was put back to its pre-shot size (pre_size): the size is restored explicitly and Settings.Resolution is read back (the
        main window is toggled only as a fallback when the size did not come back: toggles 0 otherwise); ok false is a warning (the view may be the wrong size or stale; error names both sizes).
        view focuses a visual (focus='Line3') or sets position/target as '(x,y,z)' metres (Y up) and returns the camera
        after the move. log returns the last `lines` log lines (regex `filter`), capped, with a truncated flag.
        series takes one shot per view, in order: `views` is a list of {name, position, target} or {name, focus}, or
        `view_set` names a file in the views folder of the data folder (E3D_DATA_DIR; {"views": [...]}), and `series`
        is a bare folder name. Frames go to e3d-mcp\\shots\\<series>\\<NN>-<view name>.png. It records
        {name, path, private_mb} per frame and stops cleanly with stopped="memory" when a frame's private_mb is above
        max_mb. Optional max_s (positive wall seconds) stops it the same way with stopped="time" before the next frame once
        the elapsed time is over the budget. Every series reply has elapsed_s and planned. The camera is put back where it started. Every frame restores only the size (restore=size, preSize = frame 1's
        pre_size); after the batch, also on a stop or error, one e3db_view_restore runs and its reply is the top-level
        view_restore (ok false is a warning; the window is toggled only as a fallback, normally toggles 0). The result has frames, memory {first, last, peak}, view_restore and
        stopped, plus one contact sheet (sheet.png beside the frames, 320-px thumbnails three to a row) as the only
        image block; if the frames cannot be read there is no sheet and a warning says why.
        view_save reads the current camera and adds or replaces `name` in the view set file; it never moves the
        camera or touches the model. A view set path outside the views folder, absolute or with '..' gives invalid_value.
        Use this when you need to see the scene, point the camera, take a series of named views, or read the log.
        Do NOT use this when you need property values or tag state; call e3d_get or e3d_tags instead.
        """
        try:
            result, thumb = observe_mod.run_observe(
                up, action, width, height, camera, focus, position, target, lines, filter,
                views, view_set, series, max_mb, name, config, max_s)
        except E3DError as exc:
            return {"status": "error", **exc.to_dict()}
        return [result, Image(data=thumb, format="png")] if thumb else result

    @app.tool()
    def e3d_pid(
        action: str,
        graph: Optional[Dict[str, Any]] = None,
        graph_file: Optional[str] = None,
        parts_source: str = "primitive",
        group: Optional[str] = None,
        sheet_width_m: Optional[float] = None,
        plc_tags: Optional[Union[str, List[Dict[str, Any]]]] = None,
        plc_tags_file: Optional[str] = None,
        tagmap: Optional[Union[str, List[Dict[str, Any]]]] = None,
        tagmap_file: Optional[str] = None,
        replace: bool = False,
        process_options: Optional[Dict[str, Any]] = None,
        max_new_visuals: Optional[int] = None,
        params: Optional[Union[Dict[str, Any], str]] = None,
        params_file: Optional[str] = None,
        design: Optional[Dict[str, Any]] = None,
        loops: Optional[List[str]] = None,
        writes: Optional[Union[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]] = None,
        property_map: Optional[Dict[str, Dict[str, str]]] = None,
        dry_run: bool = False,
        server: Optional[str] = None,
        address: Optional[str] = None,
        spec: Optional[Dict[str, Any]] = None,
        trend_file: Optional[str] = None,
        trend_csv: Optional[str] = None,
        rules: Optional[List[Dict[str, Any]]] = None,
        timeout_s: Optional[float] = None,
    ) -> dict:
        """Build a P&ID knowledge graph (pid-to-kg JSON, schema major 1) into the open model, size and tune its process offline, then set, bind, run, record and rule-check it plant-wide.

        action: check | plan | push | verify | tagmap | solve | tune | apply | bind | loopcheck | record | rules | start | process.
        Writes to the model or runs it: push, apply (unless dry_run), bind, loopcheck, record, start and process. Read-only
        (nothing is written and the model is not run): check, plan, verify, tagmap, solve, tune and rules.
        Run, look, adjust (the order to work in): solve, tune, push, apply, bind, loopcheck, record, rules; then change the
        sidecar (or the rules' causes) and apply again, plant-wide, never one unit at a time. Size and tune offline first, with
        solve and tune; they need no model. A real PLC owns each controller: the gains of tune are for the offline reference
        model and for you to enter in the PLC, not something this tool writes into one.
        Inputs: graph = the graph object inline, or graph_file = a file name in the pid folder of the data folder
        (E3D_DATA_DIR, pid/<file>.json; .json is added to a bare name); give exactly one for every action except rules, record
        and apply with writes, else invalid_value. parts_source
        (default 'primitive') names the parts source that draws each node; an unknown name is invalid_value naming the known ones.
        group names the e3d_build group (default PID_<plant id>; letters, digits, '_', no '__'). sheet_width_m (default 40)
        is the width of one sheet in metres. plc_tags (CSV text name,data_type, or a list of {name, data_type}) or plc_tags_file
        (a file in the pid folder), and tagmap (CSV text pid_tag,plc_tag,signal[,data_type,direction,eng_lo,eng_hi,units], or a
        list of objects) or tagmap_file: at most one of each inline/file pair. replace is for push only (see e3d_build).
        Files over 20 MB are refused; a name outside the pid folder (absolute, '..') is invalid_value.
        check validates the graph and writes nothing. It returns {status, problems, warnings, counts (by node type), families,
        unmapped, logic_only, unpaired_connectors, mapping_table}; status is invalid when there are problems. The mapping_table
        lists every node type and kind the parts source draws and the family and model part it becomes.
        plan runs check, the topology, the layout and the parts list, and writes nothing. It returns {status, group, nodes,
        placement (counts), unmapped, logic_only, nudged, renamed, unrouted, bounds, parts_count, parts}; parts is the full
        e3d_build parts list (pass it to e3d_build check or push if you want to inspect or build it by hand).
        Placement rules, in order: the centre of the node's drawing bounding box on its sheet (bbox); mounted equipment on
        the top of its parent (parent); an instrument beside what it measures (measures); the midpoint of its placed
        neighbours along the flow (flow); else a row along the south edge of its sheet in flow order (row). Sheets sit
        left to right, so positions come from the sheets with flow order as the fallback. Overlaps are nudged east and
        listed in nudged; clashing visual names are renamed and listed in renamed. Pipes are drawn as cylinders and spheres.
        Placeholders: a node kind the parts source has no model for is drawn as a placeholder box (family placeholder) and
        listed in unmapped; logic-only instruments (in the PLC, DCS or a panel) get no visual and are listed in logic_only.
        push refuses with invalid_value, writing nothing, when check has problems. Otherwise it builds the plan's parts list
        with e3d_build push (same replace rule, batches, 1 mm census verdict; the group is deleted and rebuilt, so a push is
        repeatable) and adds the node report of verify. status is ok only when the build is ok and every built node
        verifies; otherwise unverified or partial. Returns the e3d_build result plus nodes and coverage.
        verify is read-only: one census of the group, then for each node that has parts its anchor visual must be in the
        group within the e3d_build tolerance (1 mm) of its planned location. Returns {status, group, exists, nodes
        [{node_id, visual, verified, observed, expected}], missing, misplaced, orphans, coverage {nodes_total, built,
        placeholders, logic_only, not_built}}. Use the same graph, parts_source, group and sheet_width_m as the push.
        tagmap runs on the planned layout, writes nothing and needs a controller tag list; the tag map is optional. A tag
        map row wins over the automatic name rules. It returns a bind plan (plan: node, signal, plc tag, property, direction,
        access) and an unmatched report: matched, ambiguous, conflicts, type_mismatch, unmatched_pid, unmatched_plc,
        logic_only, tagmap_unused, summary. It binds nothing: no tag is bound and no property is written; use action="bind"
        to apply the plan.
        Process inputs: params = the parameter sidecar (schema e3d-process-params/1: fluid, nodes {node id: fields},
        boundaries, loops) inline, or params_file = a file in the pid folder (.json is added); give exactly one for solve and
        tune. design = {setpoints {loop id: value}, splits {node: {run id: fraction}}, sources {boundary id: m3/h},
        velocity_band_m_s [lo, hi]}, all optional. loops = loop ids to tune (default every loop).
        solve is read-only. It finds the steady operating point by mass balance (flows, pump duty points, valve openings, tank
        levels, line velocities). Returns {status ok|flagged, ok, flags [{flag, node, message}], chain_flows_m3h, run_flows_m3h,
        pumps, valves, tanks, velocities_m_s, run_scalars, decided, params_out}; params_out is the sidecar with the solved
        opening0_frac, level0_frac and speed0_frac filled in. A pump that cannot deliver, a tank that does not balance, a
        velocity out of range, a loop with no valve authority, or too little data is a flag, never a guess.
        tune is read-only. It bump-tests every loop on the reference model in one staggered run, fits a model and returns, per
        loop, {fit, gains {kc, ti_s, action}, check {settled, settle_s, overshoot_frac, iae, oscillating}}.
        apply WRITES. Give writes = {visual: {property: value}} (or a list of {visual, properties}), or a sidecar (params or
        params_file) with graph or graph_file and property_map = {family: {field: property}}; fields with no map entry come back in
        unmapped_fields, never guessed. Every pair is set with ONE bridge call, which resolves them all first and writes nothing if
        any visual or property is unknown or read-only (invalid_value). dry_run=true validates only and writes nothing. Returns
        {status, dry_run, written, verified, results [{visual, property, before, after, written, verified, error}]}.
        bind WRITES. server (required: the tag server name) and plc_tags or plc_tags_file (tagmap optional) give the tagmap plan, then every
        planned pair is bound in ONE cycle: one disconnect, one load, one bind, access per pair, one read-back and one connect.
        Missing signal properties are created first. address (a logixecho:// target, only when the server must be added)
        and timeout_s (seconds for the connect and disconnect polls) are optional. Returns the tagmap result (plan, matched,
        ambiguous, conflicts, type_mismatch, unmatched_pid, unmatched_plc, logic_only, tagmap_unused, summary) plus {status,
        bound, already_bound, skipped [{pid_tag, signal, plc_tag, code, message}], not_bound, created_properties, access,
        previous_state, observed_state, verified}. A second bind reports every pair already_bound.
        loopcheck WRITES test values and then restores them (the model runs a short step). Same inputs as bind (server must be
        Connected; no address). Drives each to_plc property, runs the model one step, reads every tag, compares model and tag
        (REAL within 0.1 %, BOOL exactly), restores. from_plc pairs are only read. Returns {status, server, step_s, pairs
        [{pid_tag, signal, plc_tag, visual, property, direction, wrote, model_value, plc_value, match, error}], passed, failed,
        skipped, restored}.
        record WRITES (it runs the model and may reset it) and saves a CSV to the trends folder. spec = {name, duration_s,
        sample_s, reset, properties [{visual, property, column}], tags [{server, tag, column}], events [{t_s, kind set|force,
        visual, property, server, tag, value, label}], overwrite, timeout_s}. sample_s must be a binary fraction of a second: a
        power of two from 1/32 to 64 (0.03125, 0.0625, 0.125, 0.25, 0.5, 1, 2, 4 ...), because a model step that is not a whole
        number of ticks stalls the app; 0.1 or 0.3 are invalid_value. duration_s is a multiple of sample_s. All problems are
        reported together before anything runs. timeout_s (wall seconds) fills spec.timeout_s when the spec has none. Returns
        {status ok|unverified|incomplete|error, name, path, rows, columns, duration_s, sample_s, events, read_errors, wall_ms,
        complete}.
        rules is read-only. trend_file (a CSV in the trends folder; .csv is added) or trend_csv (the CSV text), exactly one, and
        rules = a list of {type, id?, context?, ...} (types: level_band, no_overflow, no_run_dry, loop_settles, pump_cycling,
        mass_balance, interlock_fired; every threshold is yours to give). Returns {status pass|fail|error, results,
        worst_offenders, passed, failed, errors, rows}; a failing rule has excess, worst and a suggestion. Read the whole
        report and change every failing item at once.
        Parts sources (parts_source): 'primitive' (the default; boxes, cylinders and spheres, every action as before) and
        'tanks_and_pipes' (the Tanks and Pipes catalog parts, sized in SI from the sidecar, joined by guarded part-to-part pipes,
        pumps and valves mounted on the pipes). start and process exist for tanks_and_pipes only; with 'primitive' they are
        invalid_value naming tanks_and_pipes.
        With tanks_and_pipes: check and plan add catalog (per node: the catalog item or 'fallback'), connections, unconnectable
        (chains that cannot be joined, each with the reason), size_writes (SI, one modify_visual) and, when params or params_file
        is given, duty_writes (the pump duty of the 0019 solution); they write nothing. push builds in this order: Tanks and
        Pipes must be loaded (else invalid_value, nothing written), one reset, the fallback parts and the process_host box,
        the catalog parts (named by Id), one sizing call, place, then ONE pair per connect call (only in the reset state),
        the mounts of pumps, valves and meters on the pipes, the duty, a final reset (nothing is left running) and a read-back.
        params or params_file (optional for push, check, plan and verify) sizes the parts and solves the duty. max_new_visuals
        (default 800) is the visual-count guard: when one connect adds more than that, or its reply says runaway, push stops
        with status 'runaway' and makes no further connect, mount or write. verify (read-only) reads the model against the plan
        and returns the 0018 shape plus connections and mounts. Everything written into Tanks and Pipes is SI (m, m3/s, Pa,
        fractions) and goes through modify_visual; only booleans go through e3db_set_many.
        start (needs graph and params or params_file) runs the start sequence step by step: reset, energise, open, activate,
        start; each step is read back and a step that does not verify stops it (status unverified, stopped_at). No connect is
        made. start must follow every reset: the Tanks and Pipes Start and Active properties can revert on a reset.
        process (needs graph, params or params_file and a sidecar with an analyser curve) builds the pH and lime script layer
        config offline and installs the PidProcess script on <group>__process_host (push builds that host). process_options =
        {dt_s (a binary fraction, default 0.25), zones {tank id: n}, dissolution_tau_s {node id: seconds}, c0 {tank id: number}
        (the start concentration of a tracked tank, same unit as the inflow conc; without it every reset is a cold start),
        scalar, mirrors [{visual, from, to, scale, offset}]}; plc_tags (and tagmap) add the mirrors of the scaled bind pairs. The flow readings
        come from the connection plan (pump CurrentFlow, flow meter Flow, flow source Flow). A config with problems is
        invalid_value and nothing is written. Returns {status, host, project, created, compiled, verified, config_bytes,
        group, dt_s, scalar, tanks, analysers, mirrors, flows}.
        bind and loopcheck with tanks_and_pipes bind a pair whose units differ from the native ones (a percent level or valve
        output, a flow in m3/h, a speed in percent) to a mirror property (<Property>_PLC, or Speed for the speed pair) that the
        script layer copies to or from the native property; each plan entry gains scale and native_property, a mirrored one also
        mirror, offset and copy. Run process before bind so the mirrors exist, and give the sidecar (params) with the rated flow
        of a pump bound by speed in percent.
        Order for tanks_and_pipes: solve, push, process, bind, start, record with reset: false, rules. e3d_document save keeps
        the build. record without reset: false resets the model and undoes start, except with tanks_and_pipes (below).
        record start hook: record with parts_source='tanks_and_pipes' and spec.reset true takes the graph (graph or graph_file)
        and the sidecar (params or params_file) too, validates the spec first, runs start after the reset (the 0019 solution of
        the sidecar) and, only when start returns ok, records with reset false. The result is the record result plus start; when
        start is not ok nothing is recorded and the result is {status: unverified, action: record, recorded: false, start}. A
        missing graph or sidecar is invalid_value naming the start sequence, before anything runs. With reset false or absent,
        or with the primitive source, record is as above and needs neither.
        Use this when you have a P&ID graph and need to check it, preview its model layout, build it into the open model,
        verify the build, size and tune its process, set parameters plant-wide, bind its tags in one cycle, check the loops,
        record a run and judge it against rules, or match its instrument tags to a PLC tag list.
        Do NOT use this when you only need a hand-made group of primitives; call e3d_build instead. Do NOT use it to read or
        force a single tag or to bind one tag by hand; call e3d_tags instead.
        """
        return _enveloped(lambda: pid_mod.run_pid(
            up, audit, config, action, graph, graph_file, parts_source, group, sheet_width_m, plc_tags, plc_tags_file,
            tagmap, tagmap_file, replace, process_options, max_new_visuals, params, params_file, design, loops, writes,
            property_map, dry_run, server, address, spec, trend_file, trend_csv, rules, timeout_s))

    @app.tool()
    def e3d_record(
        action: str,
        name: Optional[str] = None,
        keyframes: Optional[List[Dict[str, Any]]] = None,
        fps: Optional[float] = None,
        series: Optional[str] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
        interpolation: Optional[str] = None,
        confirm: Optional[bool] = None,
        raw: Optional[str] = None,
        usd: Optional[str] = None,
        timeout_s: Optional[float] = None,
        duration_s: Optional[float] = None,
    ) -> Any:
        """Record the run to a raw3d file, film a camera path through the model, or export a recording to Omniverse USD.

        action: start(name) | stop | status | path(keyframes, fps, series, width?, height?, interpolation?) | connector |
        connector_install(confirm?) | usd_export(raw, usd?, timeout_s?, duration_s?).
        start begins App.StartVideoRecording into Documents\\e3d-mcp\\recordings\\<name>.raw3d on the UI thread. name is a
        bare name (letters, digits, '.', '_', '-', max 64; no path, no '..'); an existing file is never overwritten and a
        second start while one is running is refused, both with invalid_value. Returns {name, path, recording, model_t}.
        stop ends the recording and reads the file back: {path, bytes, duration_s (model seconds), entries (zip entries),
        is_zip, model_t [start, end]}. An empty file, or one that is not a zip, gives status unverified with problems.
        status says whether a recording is running and writes nothing (it is the read-only part).
        path films a camera path and RUNS the model, so it is here and not in e3d_observe. keyframes is a list of
        {t, position, target} (t in model seconds from the path start, strictly increasing; position and target
        '(x,y,z)' metres or [x, y, z]); interpolation is linear (default) or catmull_rom (smooth, passes through every
        keyframe). 1/fps must be a multiple of 1/32 s (fps 32, 16, 8, 4, 2 or 1) and at most 600 frames
        (floor((t_last - t_first) * fps)) are taken, else invalid_value before anything runs. series is a bare folder
        name; per frame the model runs 1/fps s (e3db_run_for), the camera moves (e3db_view) and a shot is saved
        (e3db_view_shot) to e3d-mcp\\shots\\<series>\\<NNNN>.png. Frame k shows the model k/fps s after the start.
        Frames restore only the view size (restore=size, preSize = frame 1's pre_size) and one e3db_view_restore runs after
        the batch, also on a stop or error; its reply is the top-level view_restore (ok false is a warning; the window is toggled only as a
        fallback, normally toggles 0).
        Returns {frames {count, first, last}, model_t [start, end], unverified, memory, stopped, sheet, camera_restored,
        view_restore}; the one image block is a contact sheet of at most 12 evenly spaced frames, and the camera is put back. The model
        stays advanced; it is not reset.
        connector reports whether the Omniverse connector (Demo3D.Components.NvidiaOmniverse, Emulate3D.NvidiaOmniverse) is
        installed and its version; it writes nothing. connector_install is idempotent: an installed connector returns
        already_installed and makes no install call; without confirm=true it returns only the plan; with confirm=true the
        bridge checks CanInstall and installs the newest Emulate3D.NvidiaOmniverse from the package feed (then the
        connector is polled; status unverified if it does not resolve yet). A feed that needs the store sign-in is
        capability_missing; no login is ever typed.
        usd_export(raw, usd?, timeout_s=300, duration_s?) turns a raw3d recording into USD with the connector (UI thread: the app is
        busy until it finishes, about a minute per 44 s of recording). raw is the bare name start returned (for example
        line-run-40s, optional .raw3d) or the full path stop returned; paths must be inside Documents\\e3d-mcp\\recordings,
        raw ends in .raw3d, usd in .usd. usd defaults to <stem>\\<stem>.usd in the recordings folder, so each export gets its
        own Materials\\ folder; an existing usd is never overwritten (use a new name to retry). No connector is
        capability_missing. Returns {raw, usd, usd_bytes, textures (tN.* files unzipped into Materials\\ beside the usd),
        prim_count, time_codes [start, end], time_codes_source ('xform'), time_codes_authored, duration_s, wall_ms}.
        When pxr (extra omniverse: usd-core) is installed in the service, the range is derived from the xform samples
        only (xformOp:* and transform attributes; visibility samples are ignored). It is set and saved
        (time_codes_authored true) when startTimeCode == endTimeCode or the old end lies beyond the last xform sample;
        otherwise it is left alone. duration_s (optional, model seconds, > 0) clamps the end to
        start + duration_s * timeCodesPerSecond; the reply's duration_s is the resulting range in seconds.
        Without pxr, prim_count and time_codes are null with a warning. A timeout does not stop the
        export in the app.
        Every argument is validated before the bridge is called, so a refusal writes nothing. An invalid_value reply
        carries a record-specific hint (pass a bare name, not a path; an existing recording is never overwritten).
        Use this when you need a raw3d recording of a run, a USD export of one, or a film of the model from a moving camera.
        Do NOT use this when you need one picture or a set of named views; call e3d_observe instead.
        """
        try:
            result, sheet = film_mod.run_record(
                up, audit, action, name, keyframes, fps, series, width, height, interpolation,
                confirm, raw, usd, timeout_s, duration_s)
        except E3DError as exc:
            return {"status": "error", **exc.to_dict()}
        return [result, Image(data=sheet, format="png")] if sheet else result

    @app.tool()
    def e3d_replay(
        action: str,
        csv: str,
        mapping: Optional[Dict[str, Any]] = None,
        mapping_file: Optional[str] = None,
        start_row: int = 0,
        max_rows: Optional[int] = None,
        reset: bool = False,
        warmup_s: float = 0,
        frames_per_row: int = 0,
        series: Optional[str] = None,
        view: Optional[str] = None,
        width: int = observe_mod.DEFAULT_WIDTH,
        height: int = observe_mod.DEFAULT_HEIGHT,
        timeout_s: float = replay_mod.DEFAULT_TIMEOUT_S,
    ) -> dict:
        """Replay a recorded window (a CSV) into the open model, row by row, and verify each step.

        action: check | run. csv = a file in the replay folder of the data folder (E3D_DATA_DIR, replay/<file>.csv).
        The mapping (inline as mapping, or mapping_file = replay/<file>.json) is {time_column, step_s (default 1), signals
        [{column, kind value|delta|rising|lookup, targets [{visual, property}]}]}. value: cell times scale plus offset when
        the cell is a number, else the text. delta: this row minus the previous, then scale and offset; row 0 writes the
        required first. rising: when_true (default true) if the cell grew since the previous row, else when_false (default
        false). lookup: table of cell text -> value, with optional default; a cell with no entry is reported in unmatched
        and nothing is written for it.
        check reads the header, counts rows, verifies the signal columns exist and resolves every target with one
        e3db_get_props per visual (exists, not read-only); it returns the plan and unused_columns and writes nothing.
        run: reset=True first resets the model (e3db_reset_safe); then the first row is applied and warmup_s model seconds
        run (a synthetic start, not recorded history); then per row only the changed targets are written in one
        e3db_set_many call (read back, verified) and step_s model seconds run with e3db_run_for, in frames_per_row equal
        substeps (one step when 0) with one e3db_view_shot per substep to e3d-mcp\\shots\\<series>\\<row>-<sub>.png (needs
        series). Frames use restore=size with preSize = frame 1's pre_size; after the run (also on a stop or error) one
        e3db_view_restore runs and the result has a top-level view_restore (ok false is a warning; the window is toggled only as a
        fallback, normally toggles 0).
        view = '<set>/<name>' from the views folder moves the camera first. A substep, step_s / max(frames_per_row, 1),
        must be a positive multiple of 1/32 s or the call is refused with invalid_value (the model stalls on any other step).
        Each substep must end within the run tolerance of its target; rows whose time or writes did not verify are listed
        in unverified. The run stops cleanly at max_rows (default 100), after timeout_s wall seconds, or on a bridge error,
        and returns next_row to pass as start_row. Result: {status, rows_done, next_row, model_t [start, end], writes,
        unverified, unmatched, unused_columns, frames {count, first, last}, memory?, start_state, log}; start_state says in
        words whether it was reset and warmed up for N model-s (synthetic) or taken as found; log is the path of a JSONL file
        in replay/runs/ with one line per row (row, time cell, t0, t1, writes, unverified, frames), never returned inline.
        Use this when you need to drive the model with recorded data and see how it behaves, row by row.
        Do NOT use this when you need to change a few properties once; call e3d_set instead.
        """
        return _enveloped(lambda: replay_mod.run_replay(
            up, audit, config, action, csv, mapping, mapping_file, start_row, max_rows, reset, warmup_s,
            frames_per_row, series, view, width, height, timeout_s))

    @app.tool()
    def e3d_run(
        action: str,
        until: Optional[str] = None,
        seconds: Optional[float] = None,
        mode: str = "Fast",
        timeout_s: int = 180,
    ) -> dict:
        """Run, stop or reset the simulation and return verified evidence.

        action: until (needs until, e.g. 'time>=30', 'visuals>=5' or 'Line3.PE1.IsBlocked==true',
        ops ==, !=, >=, <=, >, <), for (needs seconds, 0 < seconds <= 600), stop, or reset.
        mode is Fast or Normal. A malformed condition gives invalid_value and nothing runs.
        Returns status, action, met, condition, observed, t0, t1, wall_ms and verified.
        A reset also returns warnings and actuators when a lift actuator (IsActivated and BladeState) reads
        inconsistent before or after it, e.g. a blade left looking raised: write IsActivated only while running or after a reset.
        Use this when you need the model to advance, halt at a condition, stop, or return to time 0.
        Do NOT use this when you only need current state; call e3d_status instead.
        """
        return _enveloped(lambda: core.run_sim(up, audit, action, until, seconds, mode, timeout_s))

    @app.tool()
    def e3d_scene(
        action: str,
        creator: Optional[str] = None,
        template: Optional[str] = None,
        top_color: Optional[Any] = None,
        bottom_color: Optional[Any] = None,
        show_floor: Optional[bool] = None,
        visual: Optional[str] = None,
        image: Optional[str] = None,
        length: Optional[float] = None,
        width: Optional[float] = None,
        height: Optional[float] = None,
        conveyor: Optional[str] = None,
        verify_s: Optional[float] = None,
    ) -> dict:
        """Set what a source creates, the scene background and floor, or a texture on a visual, and read it back.

        action: load_type(creator, template, length?, width?, height?, conveyor?, verify_s=6) | scene(top_color?, bottom_color?, show_floor?) | texture(visual, image) | get.
        load_type makes the first item of a load creator (source) copy the visual `template`; a visual that is not a
        load creator, or a creator with no items, is refused with invalid_value. Returns {creator, template, items, before,
        factory, factory_type, from_visual, load_size, motion, model_time, note}.
        The load size is length, width and height in metres as given, else the template's own size (BoxVisual Width/Depth/Height;
        CylinderVisual 2*Radius, 2*Radius, Length, and a cylinder load must be round; SphereVisual 2*Radius on all three,
        which must be equal; any other type its Length/Width/Height), else its world bounds; unreadable and not given is invalid_value and nothing is written. conveyor (a visual name) refuses a
        width above its Width. load_size is {length, width, height, source: given|template} read back from the snapshot.
        verify_s (default 6, 0 skips) then RUNS the model: a census of the loads, verify_s/2 model-s, a census, again
        verify_s/2, a census. motion is {created, moved, max_displacement_m, size_ok, verify_s}: moved means a new load
        moved over 0.05 m between the last two censuses, size_ok means it is within 5% of the target size. No load created,
        none moved or a wrong size gives status unverified with problems. Model time advances and is not reset.
        scene writes the scene background and floor: top_color and bottom_color are '#RRGGBB' or [r, g, b] (0-255),
        show_floor is true or false; at least one is required and values left out are not touched. Returns
        {top_color, bottom_color, show_floor} read back from the scene.
        texture puts an image on the material of `visual`; image = a file name in the textures folder of the data folder
        (E3D_DATA_DIR, textures/<file>.png|jpg|jpeg|bmp). An absolute path, '..' or a missing file gives invalid_value.
        The texture is added to the document once: the same file again reuses it (added=false). Returns {visual, texture,
        added, textures, applied, width, height}.
        get reads the scene and writes nothing.
        Every value is validated before the bridge is called, so a refusal writes nothing. status is ok only when the
        read-back matches the request, else unverified with the differences in problems.
        Use this when you need to change what a source creates, the background colours or floor, or put a picture on a visual.
        Do NOT use this when you need to set ordinary visual properties or a plain colour; call e3d_set instead.
        """
        return _enveloped(lambda: scene_mod.run_scene(
            up, audit, config, action, creator, template, top_color, bottom_color, show_floor, visual, image,
            length, width, height, conveyor, verify_s))

    @app.tool()
    def e3d_set(visual: str, properties: Dict[str, Any], dry_run: bool = False) -> dict:
        """Set properties on one visual and verify each by reading it back.

        Returns one result per property (status, target, written, before, observed, verified,
        verificationError, evidence); top-level status is ok only when every property verified.
        Unknown, read-only or invalid values refuse the whole call: nothing is written.
        dry_run=True validates without writing.
        Writing IsActivated on a lift (a visual with BladeState) while the model is not running adds a warning and the
        read-back blade_state; it never refuses. A lift only moves while model time advances, so run the model briefly before any reset.
        Use this when you need to change visual properties such as Speed or a colour enum.
        Do NOT use this when you only want to read values; call e3d_get instead.
        """
        return _enveloped(lambda: core.set_props(up, audit, visual, properties, dry_run))

    @app.tool()
    def e3d_status() -> dict:
        """Call this first. One-shot state: capabilities, document, tag servers, bridge state (document name/path, time, camera).

        Use this when starting a session or verifying state after an action.
        Do NOT use this when only checking connectivity; call e3d_health instead.
        """
        return status(up)

    @app.tool()
    def e3d_tags(
        action: str,
        server: Optional[str] = None,
        address: Optional[str] = None,
        tag: Optional[str] = None,
        tags: Optional[List[str]] = None,
        visual: Optional[str] = None,
        property: Optional[str] = None,
        value: Optional[Any] = None,
        search: Optional[str] = None,
        limit: int = tags_mod.DEFAULT_LIST_LIMIT,
        timeout_s: float = tags_mod.DEFAULT_TIMEOUT_S,
        access: Optional[str] = None,
    ) -> dict:
        """Tag-server IO that reports OBSERVED state, never the upstream claim.

        action: servers | add(server, address?) | configure(server, address) | connect(server) | disconnect(server) | list(server, search?)
        | load(server, tags) | unload(server, tags) | bind(server, tag, visual, property) | unbind(server, visual,
        property) | read(server, tags) | force(server, tag, value). timeout_s (default 15) bounds connect and add polling.
        add creates a new tag server and, with an address, configures it in the same call (one call sets up an Echo
        link); it refuses an existing name (invalid_value) and an off-box address (target_not_emulator) before
        creating anything. A bridge invalid_value on configure (a refused address, restored) comes back as invalid_value.
        bind takes access = read_from_plc | write_to_plc (invalid_value otherwise), set while the server is
        disconnected; omitted, a custom property (such as a lamp's Lit) defaults to read_from_plc so the PLC drives
        it, and any other property keeps Emulate3D's choice. The bind result reports access (read back, or null) and
        custom.
        configure accepts only emulator targets (builtintag://, logixecho://127.0.0.1/<controller>/<chassis>,
        opc.tcp://127.*); anything else gives target_not_emulator and nothing is written. connect polls the server
        state and gives server_connect_failed if it never reaches Connected. bind refuses a missing tag
        (tag_not_found, did_you_mean) or a duplicate binding, and briefly disconnects the server. load refuses
        TIMER/COUNTER/UDT tags (tag_type_unsupported), but a direction word (Input/Output/Bidirectional) is not a type.
        force is verified by a fresh read-back.
        Use this when you need to configure, connect, bind, load, read or force tags on a tag server.
        Do NOT use this when you need visual properties; call e3d_get or e3d_set instead.
        """
        return _enveloped(lambda: tags_mod.run_tags(
            up, audit, config, action, server, address, tag, tags, visual, property, value, search, limit, timeout_s,
            access))

    return app
