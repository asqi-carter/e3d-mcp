// E3dBridge: in-app tools for the Emulate3D 2026 built-in MCP server (e3d-mcp bridge).
// Fills gaps found 2026-10-26 (see docs/spec/EMULATE3D-FINDINGS.md): safe reset (document_reset crashes
// cross-thread), exact run-for / run-until, screenshots, save-a-copy, tag-server address config,
// runtime tag read/force, sensor/motor snapshot, log tail, verified property writes, and a delayed
// web-server restart so new tools register without the GUI.
//
// Contract rules (docs/spec/SPEC.md §2, PRD 0002):
//  * Every [McpServerTool] returns McpResult<T> or Task<McpResult<T>>, never a bare string: the string
//    overload of ExecuteMcpCommand swallows exceptions (bug B7). Each tool body catches its own
//    exceptions and reports Result = {"e3db_error":{"code","message"}} with a code from SPEC.md §2.
//  * No late-bound C# typing; reflection is used where a type is not public.
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Drawing.Imaging;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Threading.Tasks;
using Demo3D.Gui;
using Demo3D.Mcp;
using Demo3D.TagServer;
using Demo3D.Visuals;
using Demo3D.Visuals.Direct3D;
using Microsoft.DirectX;
using ModelContextProtocol.Server;

[McpServerToolType]
[Description("E3dBridge in-app tools: safe reset, run-for / run-until, status, verified property writes, screenshots, save copy, tag server config, runtime tag read/force, sensor snapshot, log tail, camera, MCP restart, bridge health.")]
public class E3dBridgeTools(McpPermissionHolder permissions) : McpToolBase(permissions) {

    /// <summary>Bridge version reported by e3db_health. Must equal service BRIDGE_MIN_VERSION.</summary>
    public const string BridgeVersion = "0.14.0";

    // Error codes (SPEC.md §2). Only codes from that list are used.
    const string UnknownArgument = "unknown_argument";
    const string UnknownProperty = "unknown_property";
    const string ReadonlyProperty = "readonly_property";
    const string InvalidValue = "invalid_value";
    const string TagNotFound = "tag_not_found";
    // Timeouts and unexpected in-app exceptions: the app did not do what it was asked.
    const string AppNotResponding = "app_not_responding";

    static readonly System.Globalization.CultureInfo Inv = System.Globalization.CultureInfo.InvariantCulture;

    /// <summary>Typed refusal carrying a SPEC.md §2 error code.</summary>
    sealed class ToolError(string code, string message) : Exception(message) {
        public string Code { get; } = code;
    }

    // Failures travel in Result (the only channel proven to survive live; ErrorMessage arrives as an empty body).
    static McpResult<string> Fail(string code, string message) => new McpResult<string> { Result = JsonSerializer.Serialize(new { e3db_error = new { code, message } }) };
    static McpResult<string> Ok(object payload) => new McpResult<string> { Result = JsonSerializer.Serialize(payload) };

    static McpResult<string> ToFailure(Exception e) {
        while (e is TargetInvocationException && e.InnerException != null) e = e.InnerException;
        return e is ToolError te ? Fail(te.Code, te.Message) : Fail(AppNotResponding, $"{e.GetType().Name}: {e.GetBaseException().Message}");
    }

    // All model/UI work goes through the UI thread. The built-in document_reset skips this and crashes.
    // The try/catch sits INSIDE the delegate handed to app.Invoke: a throw that leaves that delegate is logged
    // and swallowed by the app live and arrives as an empty body (F19). The exception is carried out of the
    // delegate and rethrown on the calling thread, so every caller (RunCaught, the async run_for/run_until)
    // sees it with its original stack.
    static T OnUi<T>(IBuilder app, Func<T> f) {
        if (!app.InvokeRequired) return f();
        T result = default;
        Exception caught = null;
        app.Invoke(new Func<int>(() => {
            try { result = f(); }
            catch (Exception e) { caught = e; }
            return 0;
        }), null);
        if (caught != null) System.Runtime.ExceptionServices.ExceptionDispatchInfo.Capture(caught).Throw();
        return result;
    }

    /// <summary>Run a synchronous body on the UI thread; every exception, typed or not, becomes an e3db_error
    /// result. <see cref="OnUi{T}"/> carries a throw out of <c>app.Invoke</c> and rethrows it here, so nothing
    /// is lost on the way (F19).</summary>
    McpResult<string> RunCaught(McpPermission permission, Func<IBuilder, McpResult<string>> body) =>
        ExecuteMcpCommand(permission, app => {
            try { return OnUi(app, () => body(app)); }
            catch (Exception e) { return ToFailure(e); }
        });

    /// <summary>The async twin of <see cref="RunCaught"/> for a tool that must wait off the UI thread between UI steps (the view restore sleeps
    /// while the window resizes). The body stays on the tool thread and takes the UI thread one <see cref="OnUi{T}"/> step at a time; every
    /// exception, typed or not, becomes an e3db_error result.</summary>
    Task<McpResult<string>> RunCaughtAsync(McpPermission permission, Func<IBuilder, Task<McpResult<string>>> body) =>
        ExecuteMcpCommandAsync(permission, async app => {
            try { return await body(app); }
            catch (Exception e) { return ToFailure(e); }
        });

    /// <summary>Restart the web server on the UI thread after <paramref name="delayMs"/> (the proven
    /// E3dbRestartMcp path). Used after a document replace: Web Configuration is per document and the server
    /// stops with the old one.</summary>
    static void ScheduleServerRestart(IBuilder app, int delayMs) {
        _ = Task.Run(async () => {
            await Task.Delay(delayMs);
            _ = app.BeginInvoke(new Func<Task>(() => app.WebConfiguration.RestartServerAsync()), null);
        });
    }

    // ---- orientation / meta ----

    [McpServerTool, Description("Bridge liveness and capabilities: JSON {bridge_version, features[]}. features lists every e3db_* tool name and the condition forms e3db_run_until accepts. Use this when checking that the bridge is present and new enough. Do NOT use this when you need model state (use e3db_status).")]
    public McpResult<string> E3dbHealth() {
        try {
            var features = ToolNames().Concat(ConditionForms).ToList();
            return Ok(new { bridge_version = BridgeVersion, features });
        } catch (Exception e) { return ToFailure(e); }
    }

    static readonly string[] ConditionForms = {
        "condition:time>=N",
        "condition:visuals>=N",
        "condition:Visual.Property<op>value",
    };

    static IEnumerable<string> ToolNames() =>
        typeof(E3dBridgeTools).GetMethods(BindingFlags.Public | BindingFlags.Instance | BindingFlags.DeclaredOnly)
            .Select(m => (m, a: m.GetCustomAttribute<McpServerToolAttribute>()))
            .Where(x => x.a != null)
            .Select(x => x.a.Name ?? SnakeCase(x.m.Name))
            .OrderBy(n => n, StringComparer.Ordinal);

    // Same rule the ModelContextProtocol SDK uses to name tools: E3dbStatus -> e3db_status.
    static string SnakeCase(string name) {
        var sb = new StringBuilder();
        for (int i = 0; i < name.Length; i++) {
            char c = name[i];
            if (char.IsUpper(c)) {
                if (i > 0 && !char.IsUpper(name[i - 1]) && name[i - 1] != '_') sb.Append('_');
                sb.Append(char.ToLowerInvariant(c));
            } else sb.Append(c);
        }
        return sb.ToString();
    }

    [McpServerTool, Description("One-call state as JSON: {time, running, speed, document:{name,path,ai_modified,needs_save}, process_started_utc, visual_count, servers:[{name,state}], camera:{position,target}}. Use this first and after any doubt about state. Do NOT use this when you need per-visual detail (use find/get tools).")]
    public McpResult<string> E3dbStatus() =>
        RunCaught(McpPermission.AllowSceneRead, app => {
            var d = app.Document;
            var servers = d.Connections.Servers.Select(s => new { name = ServerName(s), state = s.State.ToString() }).ToList();
            var c = app.Camera;
            // AIModified is stored in the file (<AiModified>1</AiModified> in Model.xml), so it is set again when a saved
            // document is opened; only NeedsSave says there is unsaved work. null when the read throws (the service then fails closed).
            bool? needsSave = null;
            try { needsSave = d.NeedsSave; } catch (Exception) { needsSave = null; }
            // Process start time (ISO 8601 "o" with offset): the earliest moment the service could have written to this app run.
            // null when the read throws (the service then fails closed).
            string processStarted = null;
            try { processStarted = new DateTimeOffset(System.Diagnostics.Process.GetCurrentProcess().StartTime.ToUniversalTime()).ToString("o", Inv); } catch (Exception) { processStarted = null; }
            return Ok(new {
                time = d.Time,
                running = app.Running,
                speed = (double)app.RequestedRunSpeed,
                document = new { name = d.Name, path = d.Path, ai_modified = d.AIModified, needs_save = needsSave },
                process_started_utc = processStarted,
                visual_count = d.Visuals.Count(),
                servers,
                camera = new { position = Vec(c.Position), target = Vec(c.Target) },
            });
        });

    // ---- run control ----

    [McpServerTool, Description("Reset the simulation safely (marshalled to the UI thread). Use this instead of document_reset, which crashes the app with a cross-thread exception in 19.2.1. Lift actuators (visuals with IsActivated and BladeState) are read before and after the reset; the reply lists only those inconsistent before or after (a blade that reads raised while its IsActivated says otherwise). Returns JSON {time, actuators:[{visual, before:{is_activated, blade_state, target_blade_state}, after:{...}, inconsistent_before, inconsistent_after}]}; a read that throws is reported on that visual and never fails the reset.")]
    public McpResult<string> E3dbResetSafe() =>
        RunCaught(McpPermission.AllowSceneAnimationControl, app => {
            var before = ScanActuators(app);
            app.Reset();
            try { ReattachLampHooks(app); } catch (Exception) { }
            var after = ScanActuators(app);
            var rows = new List<object>();
            foreach (var b in before) {
                var a = after.FirstOrDefault(x => ReferenceEquals(x.Visual, b.Visual));
                if (!b.Inconsistent && !(a?.Inconsistent ?? false) && b.Error == null && a?.Error == null) continue;
                rows.Add(new { visual = b.Name, before = b.ToState(), after = a?.ToState(), inconsistent_before = b.Inconsistent, inconsistent_after = a?.Inconsistent ?? false, error_before = b.Error, error_after = a?.Error });
            }
            return Ok(new { time = app.Document.Time, actuators = rows });
        });

    /// <summary>One lift actuator read (PRD 0016): IsActivated, BladeState and TargetBladeState (null when the visual has none) or the error the read threw.</summary>
    sealed class ActuatorRead {
        public Visual Visual; public string Name; public string IsActivated; public string BladeState; public string TargetBladeState; public bool Inconsistent; public string Error;
        public object ToState() => Error != null ? new { error = Error } : new { is_activated = IsActivated, blade_state = BladeState, target_blade_state = TargetBladeState };
    }

    /// <summary>Read every lift actuator: a visual whose TypeDescriptor properties include IsActivated and BladeState. Inconsistent when BladeState differs from
    /// TargetBladeState (both known, neither InTransit; unchanged), or IsActivated is true and BladeState is Down, or IsActivated is false and BladeState is Up
    /// (PRD 0017). The live read-backs decide the pairs: a fresh blade rests at IsActivated false / BladeState Down, and writing IsActivated true reads back
    /// BladeState Up, so true/Up and false/Down are the consistent pairs. The scan only reports; it never refuses a set or reset.</summary>
    static List<ActuatorRead> ScanActuators(IBuilder app) {
        var rows = new List<ActuatorRead>();
        foreach (var v in app.Document.Visuals.ToList()) {
            PropertyDescriptorCollection pds;
            try { pds = TypeDescriptor.GetProperties(v); } catch (Exception) { continue; }
            var act = pds.Find("IsActivated", false); var blade = pds.Find("BladeState", false);
            if (act == null || blade == null) continue;
            var target = pds.Find("TargetBladeState", false);
            var r = new ActuatorRead { Visual = v, Name = v.Name };
            try {
                var isAct = act.GetValue(v);
                var bs = FormatValue(blade.GetValue(v));
                var tb = target == null ? null : FormatValue(target.GetValue(v));
                r.IsActivated = FormatValue(isAct); r.BladeState = bs; r.TargetBladeState = tb;
                bool activated = isAct is bool bb && bb;
                bool known = isAct is bool;
                r.Inconsistent =
                    (tb != null && bs != null && bs != tb && bs != "InTransit" && tb != "InTransit")
                    || (known && activated && bs == "Down")
                    || (known && !activated && bs == "Up");
            } catch (Exception e) { r.Error = e.GetBaseException().Message; }
            rows.Add(r);
        }
        return rows;
    }

    [McpServerTool, Description("Run the model for exactly N model-seconds from the current time, wait until it stops there, and return JSON evidence {status, t0, t1, target, wall_ms, mode}. document_run ignores StopAtTime, so use this instead. mode: Fast (default) or Normal (real time). Max 600 model-s; times out after timeoutSec wall seconds (error).")]
    public Task<McpResult<string>> E3dbRunFor(
        [Description("Model seconds to advance, 0 < seconds <= 600.")] double seconds,
        [Description("Fast or Normal.")] string mode = "Fast",
        [Description("Wall-clock timeout in seconds (default 120).")] int timeoutSec = 120) =>
        ExecuteMcpCommandAsync(McpPermission.AllowSceneAnimationControl, async app => {
            try {
                if (!(seconds > 0 && seconds <= 600)) throw new ToolError(InvalidValue, "seconds must be in (0, 600]. Nothing was run.");
                if (!Enum.TryParse<RunMode>(mode, true, out var rm) || rm == RunMode.Step) throw new ToolError(InvalidValue, "mode must be Fast or Normal. Nothing was run.");
                double t0 = 0, target = 0; bool started = false;
                var sw = System.Diagnostics.Stopwatch.StartNew();
                OnUi(app, () => { t0 = app.Document.Time; target = t0 + seconds; started = app.RunToTime(target, rm); return 0; });
                double t = t0, last = double.NaN; int still = 0;
                while (sw.Elapsed.TotalSeconds < timeoutSec) {
                    await Task.Delay(50);
                    t = OnUi(app, () => app.Document.Time);
                    if (t >= target - 1e-9) break;
                    still = (t == last) ? still + 1 : 0; last = t;
                    if (still > 60) break; // 3 s with no progress: model stopped early
                }
                string status = t >= target - 1e-9 ? "reached" : (still > 60 ? "stalled" : "timeout");
                var evidence = new { status, run_to_time = started, t0, t1 = t, target, wall_ms = sw.ElapsedMilliseconds, mode = rm.ToString() };
                if (status == "timeout") return Fail(AppNotResponding, $"run_for timed out after {timeoutSec}s wall: {JsonSerializer.Serialize(evidence)}");
                return Ok(evidence);
            } catch (Exception e) { return ToFailure(e); }
        });

    [McpServerTool, Description("Run the model until a condition holds, then stop at that moment. Condition forms: 'time>=30', 'visuals>=5', 'Visual.Property==value' (ops ==, !=, >=, <=, >, <; e.g. 'Line3.PE1.IsBlocked==true'). Returns JSON evidence {met, condition, observed, t0, t1, wall_ms, mode}; met=false when the model stopped or maxModelSeconds was reached first. Wall timeout is an error. Stops the model in every case.")]
    public Task<McpResult<string>> E3dbRunUntil(
        string condition,
        [Description("Max model seconds to run before giving up (default 120, max 3600).")] double maxModelSeconds = 120,
        [Description("Fast or Normal (Normal = real time, good for video).")] string mode = "Fast",
        [Description("Wall-clock timeout seconds (default 180).")] int timeoutSec = 180) =>
        ExecuteMcpCommandAsync(McpPermission.AllowSceneAnimationControl, async app => {
            try {
                var m = System.Text.RegularExpressions.Regex.Match(condition ?? "", @"^\s*([\w\.\[\]]+)\s*(==|!=|>=|<=|>|<)\s*(.+?)\s*$");
                if (!m.Success) throw new ToolError(InvalidValue, "condition must look like 'time>=30', 'visuals>=5' or 'Line3.PE1.IsBlocked==true'. Nothing was run.");
                if (!Enum.TryParse<RunMode>(mode, true, out var rm) || rm == RunMode.Step) throw new ToolError(InvalidValue, "mode must be Fast or Normal. Nothing was run.");
                string lhs = m.Groups[1].Value, op = m.Groups[2].Value, rhs = m.Groups[3].Value;
                Func<object> read;
                if (lhs.Equals("time", StringComparison.OrdinalIgnoreCase)) read = () => app.Document.Time;
                else if (lhs.Equals("visuals", StringComparison.OrdinalIgnoreCase)) read = () => app.Document.Visuals.Count();
                else {
                    int dot = lhs.LastIndexOf('.');
                    if (dot < 1) throw new ToolError(InvalidValue, "Use Visual.Property, e.g. Line3.PE1.IsBlocked, or time / visuals. Nothing was run.");
                    string vn = lhs.Substring(0, dot), pn = lhs.Substring(dot + 1);
                    OnUi(app, () => {
                        var v = FindV(app, vn) ?? throw new ToolError(UnknownArgument, $"Visual '{vn}' not found. Nothing was run.");
                        if (TypeDescriptor.GetProperties(v).Find(pn, true) == null) throw new ToolError(UnknownProperty, $"Property '{pn}' not found on '{vn}'. Nothing was run.");
                        return 0;
                    });
                    read = () => { var v = FindV(app, vn); return TypeDescriptor.GetProperties(v).Find(pn, true).GetValue(v); };
                }
                var sw = System.Diagnostics.Stopwatch.StartNew();
                double t0 = OnUi(app, () => { var t = app.Document.Time; app.RunToTime(t + Math.Clamp(maxModelSeconds, 0.1, 3600), rm); return t; });
                object val = null; bool hit = false;
                while (sw.Elapsed.TotalSeconds < timeoutSec) {
                    val = OnUi(app, read);
                    if (Compare(val, op, rhs)) { hit = true; break; }
                    if (!OnUi(app, () => app.Running) && sw.ElapsedMilliseconds > 500) break;
                    await Task.Delay(25);
                }
                bool wallTimeout = !hit && sw.Elapsed.TotalSeconds >= timeoutSec;
                double t1 = OnUi(app, () => { app.StopRunning(); return app.Document.Time; });
                val = OnUi(app, read);
                var evidence = new { met = hit, condition, observed = Fmt(val), t0, t1, wall_ms = sw.ElapsedMilliseconds, mode = rm.ToString() };
                if (wallTimeout) return Fail(AppNotResponding, $"run_until timed out after {timeoutSec}s wall: {JsonSerializer.Serialize(evidence)}");
                return Ok(evidence);
            } catch (Exception e) { return ToFailure(e); }
        });

    [McpServerTool, Description("Stop the running model (StopRunning, marshalled to the UI thread). Returns JSON {time, running} read back after the stop; running=false means it stopped. Use this when a run must halt now. Do NOT use this to reset time (use e3db_reset_safe).")]
    public McpResult<string> E3dbStop() =>
        RunCaught(McpPermission.AllowSceneAnimationControl, app => {
            app.StopRunning();
            return Ok(new { time = app.Document.Time, running = app.Running });
        });

    // ---- writes ----

    [McpServerTool, Description("Read named properties of one visual as JSON {Name: {value, type, read_only}}; value is an invariant-culture string (a Vector3 is '(x,y,z)'). A name is resolved in order: TypeDescriptor; a custom property of the visual (HasCustomProperty, reported with custom:true); a property of one of the visual's aspects (reported with aspect:<aspect type>); a dynamic member (custom:true). The type of a custom value is the type of its value. All names are resolved first: if any is unknown NOTHING is returned and the error lists the available property names. Use this when you need current property values or to check a property is writable. Do NOT use this when you need to change a value (use e3db_set_props).")]
    public McpResult<string> E3dbGetProps(
        [Description("Visual name or path, e.g. Line3 or Line3.PE1.")] string visual,
        [Description("Property names to read.")] string[] properties) =>
        RunCaught(McpPermission.AllowSceneRead, app => {
            var v = FindV(app, visual) ?? throw new ToolError(UnknownArgument, $"Visual '{visual}' not found. Use find_visual or enumerate_document to get the exact name.");
            if (properties == null || properties.Length == 0) throw new ToolError(InvalidValue, "properties is empty.");
            var pds = TypeDescriptor.GetProperties(v);
            var found = new List<PropRef>();
            foreach (var n in properties) found.Add(ResolveProp(v, pds, n, "Nothing was read."));
            var result = new Dictionary<string, object>();
            foreach (var p in found) {
                var val = p.Get(v);
                var entry = new Dictionary<string, object> { ["value"] = Fmt(val), ["type"] = p.TypeOf(v).Name, ["read_only"] = p.ReadOnly };
                if (p.Custom) entry["custom"] = true;
                if (p.Aspect != null) entry["aspect"] = p.Aspect;
                result[p.Name] = entry;
            }
            return Ok(result);
        });

    /// <summary>One entry of e3db_get_many reads: a visual and the property names to read from it.</summary>
    public sealed class GetManyRead {
        [JsonPropertyName("visual")] public string Visual { get; set; }
        [JsonPropertyName("properties")] public string[] Properties { get; set; }
    }

    [McpServerTool, Description("Read named properties of SEVERAL visuals in one call (PRD 0019). reads is a list of {visual, properties}. Returns JSON [{visual, values:{Name: value}, error}], one entry per request entry in request order; values are invariant-culture strings (a Vector3 is '(x,y,z)'), resolved like e3db_get_props (TypeDescriptor; custom property; aspect property; dynamic member). A visual or property that cannot be resolved sets error on THAT entry (values empty, the available property names are listed) and leaves every other entry intact: a read never fails the whole call. Only a missing or empty reads list is refused (invalid_value). Use this when a trend or check must read many properties at one model time. Do NOT use this for a single visual (use e3db_get_props) or to change a value (use e3db_set_many).")]
    public McpResult<string> E3dbGetMany(
        [Description("List of {visual, properties}; properties is the list of property names to read from that visual.")] List<GetManyRead> reads) =>
        RunCaught(McpPermission.AllowSceneRead, app => {
            if (reads == null || reads.Count == 0) throw new ToolError(InvalidValue, "reads is empty. Nothing was read.");
            var output = new List<object>();
            foreach (var r in reads) {
                string name = r?.Visual;
                try {
                    if (string.IsNullOrWhiteSpace(name)) throw new ToolError(InvalidValue, "every read needs a visual name.");
                    if (r.Properties == null || r.Properties.Length == 0) throw new ToolError(InvalidValue, $"properties is empty for '{name}'.");
                    var v = FindV(app, name) ?? throw new ToolError(UnknownArgument, $"Visual '{name}' not found. Use find_visual or enumerate_document to get the exact name.");
                    var pds = TypeDescriptor.GetProperties(v);
                    // Resolve every name of this visual first: one unknown name leaves this entry without values (the others are untouched).
                    var found = new List<PropRef>();
                    foreach (var n in r.Properties) found.Add(ResolveProp(v, pds, n, "Nothing was read for this visual."));
                    var values = new Dictionary<string, string>();
                    foreach (var p in found) values[p.Name] = Fmt(p.Get(v));
                    output.Add(new { visual = name, values, error = (string)null });
                } catch (Exception e) {
                    var inner = e is TargetInvocationException && e.InnerException != null ? e.InnerException : e;
                    string msg = inner is ToolError te ? $"{te.Code}: {te.Message}" : $"{inner.GetType().Name}: {inner.GetBaseException().Message}";
                    output.Add(new { visual = name, values = new Dictionary<string, string>(), error = msg });
                }
            }
            return Ok(output);
        });

    [McpServerTool, Description("Set one or more properties on a visual and VERIFY each by reading it back. All properties are resolved first; if any is unknown, read-only or unconvertible NOTHING is written and the error lists allowed values. Returns JSON [{property, before, after, written, verified, error}]; after is the read-back value; verified=false means the read-back differs from the request (reported per property, not as a failure). dryRun=true resolves and validates only and writes nothing. Values are invariant-culture strings, e.g. {\"Speed\":\"0.5\",\"Color\":\"Red\"}.")]
    public McpResult<string> E3dbSetProps(
        [Description("Visual name or path, e.g. Line3 or Line3.PE1.")] string visual,
        [Description("Property name -> value (as text).")] Dictionary<string, string> properties,
        [Description("Resolve and validate only; write nothing.")] bool dryRun = false) =>
        RunCaught(McpPermission.AllowSceneModification, app => {
            var v = FindV(app, visual) ?? throw new ToolError(UnknownArgument, $"Visual '{visual}' not found. Use find_visual or enumerate_document to get the exact name. Nothing was written.");
            if (properties == null || properties.Count == 0) throw new ToolError(InvalidValue, "properties is empty. Nothing was written.");
            var pds = TypeDescriptor.GetProperties(v);
            // Resolve everything first, then write (refuse-before-mutate).
            var plan = new List<(PropRef p, object want, string name)>();
            foreach (var kv in properties) {
                var p = ResolveProp(v, pds, kv.Key, "Nothing was written.");
                if (p.ReadOnly) throw new ToolError(ReadonlyProperty, $"'{kv.Key}' is read-only (value stays {Fmt(p.Get(v))}). Nothing was written.");
                plan.Add((p, ConvertedFor(p, v, kv.Value, kv.Key), kv.Key));
            }
            var results = new List<object>();
            foreach (var (p, want, name) in plan) {
                object before = p.Get(v);
                if (dryRun) { results.Add(new { property = name, before = Fmt(before), after = (string)null, written = false, verified = false, error = (string)null }); continue; }
                try { p.Set(v, want); }
                catch (Exception e) { results.Add(new { property = name, before = Fmt(before), after = Fmt(p.Get(v)), written = false, verified = false, error = $"set threw {e.GetBaseException().Message}" }); continue; }
                object after = p.Get(v);
                bool ok = SameValue(after, want);
                results.Add(new { property = name, before = Fmt(before), after = Fmt(after), written = true, verified = ok, error = ok ? null : $"wrote {Fmt(want)} but read back {Fmt(after)}" });
            }
            return Ok(results);
        });

    /// <summary>One entry of e3db_set_many writes: a visual and the property values (as text) to set on it.</summary>
    public sealed class SetManyWrite {
        [JsonPropertyName("visual")] public string Visual { get; set; }
        [JsonPropertyName("properties")] public Dictionary<string, string> Properties { get; set; }
    }

    [McpServerTool, Description("Set properties on SEVERAL visuals in one call and VERIFY each by reading it back. writes is a list of {visual, property map}. Every visual and property is resolved first: if any visual is unknown, or any property is unknown, read-only or unconvertible, NOTHING is written and the error names it. Then every property is written and read back in the same per-property shape as e3db_set_props. Returns JSON [{visual, results:[{property, before, after, written, verified, error}]}], one entry per visual (entries for the same visual are merged, in first-seen order). dryRun=true resolves and validates only and writes nothing. Values are invariant-culture strings. Use this when a replay or batch must change many properties at one model time. Do NOT use this for a single visual (use e3db_set_props).")]
    public McpResult<string> E3dbSetMany(
        [Description("List of {visual, properties}; properties is a property name -> value (as text) map.")] List<SetManyWrite> writes,
        [Description("Resolve and validate only; write nothing.")] bool dryRun = false) =>
        RunCaught(McpPermission.AllowSceneModification, app => {
            if (writes == null || writes.Count == 0) throw new ToolError(InvalidValue, "writes is empty. Nothing was written.");
            // Group per visual (first-seen order), then resolve everything before the first write (refuse-before-mutate).
            var groups = new List<(string name, Dictionary<string, string> props)>();
            foreach (var w in writes) {
                if (w == null || string.IsNullOrWhiteSpace(w.Visual)) throw new ToolError(InvalidValue, "every write needs a visual name. Nothing was written.");
                if (w.Properties == null || w.Properties.Count == 0) throw new ToolError(InvalidValue, $"properties is empty for '{w.Visual}'. Nothing was written.");
                int gi = groups.FindIndex(g => g.name == w.Visual);
                if (gi < 0) { groups.Add((w.Visual, new Dictionary<string, string>())); gi = groups.Count - 1; }
                foreach (var kv in w.Properties) {
                    if (groups[gi].props.ContainsKey(kv.Key)) throw new ToolError(InvalidValue, $"'{w.Visual}.{kv.Key}' appears twice. Nothing was written.");
                    groups[gi].props[kv.Key] = kv.Value;
                }
            }
            var plan = new List<(string name, Visual v, List<(PropRef p, object want, string name)> items)>();
            foreach (var (vname, props) in groups) {
                var v = FindV(app, vname) ?? throw new ToolError(UnknownArgument, $"Visual '{vname}' not found. Use find_visual or enumerate_document to get the exact name. Nothing was written.");
                var pds = TypeDescriptor.GetProperties(v);
                var items = new List<(PropRef p, object want, string name)>();
                foreach (var kv in props) {
                    var p = ResolveProp(v, pds, kv.Key, "Nothing was written.");
                    if (p.ReadOnly) throw new ToolError(ReadonlyProperty, $"'{vname}.{kv.Key}' is read-only (value stays {Fmt(p.Get(v))}). Nothing was written.");
                    items.Add((p, ConvertedFor(p, v, kv.Value, vname + "." + kv.Key), kv.Key));
                }
                plan.Add((vname, v, items));
            }
            var output = new List<object>();
            foreach (var (vname, v, items) in plan) {
                var results = new List<object>();
                foreach (var (p, want, name) in items) {
                    object before = p.Get(v);
                    if (dryRun) { results.Add(new { property = name, before = Fmt(before), after = (string)null, written = false, verified = false, error = (string)null }); continue; }
                    try { p.Set(v, want); }
                    catch (Exception e) { results.Add(new { property = name, before = Fmt(before), after = Fmt(p.Get(v)), written = false, verified = false, error = $"set threw {e.GetBaseException().Message}" }); continue; }
                    object after = p.Get(v);
                    bool ok = SameValue(after, want);
                    results.Add(new { property = name, before = Fmt(before), after = Fmt(after), written = true, verified = ok, error = ok ? null : $"wrote {Fmt(want)} but read back {Fmt(after)}" });
                }
                output.Add(new { visual = vname, results });
            }
            return Ok(output);
        });

    [McpServerTool, Description("Save a COPY of the current model as <Desktop>\\e3ddemos\\<name>.demo3d (does not change the open document's path). name is a bare file name: any path separator or '..' is refused (invalid_value), and 'mcp-base' is always refused. Refuses to overwrite an existing file unless overwrite=true. Returns JSON {path, exported, exists, bytes}. Use this when preserving AI changes before e3db_open_document / e3db_new_document. Do NOT use this to write outside the e3ddemos folder.")]
    public McpResult<string> E3dbSaveCopy(
        [Description("Bare file name without extension, e.g. 'loop-v2'.")] string name,
        bool overwrite = false) =>
        RunCaught(McpPermission.AllowSceneModification, app => {
            var path = ResolveDemoPath(name);
            if (File.Exists(path) && !overwrite) throw new ToolError(InvalidValue, $"{path} exists (pass overwrite=true). Nothing was written.");
            Directory.CreateDirectory(Path.GetDirectoryName(path));
            bool ok = app.Document.Export(path);
            var fi = new FileInfo(path);
            return Ok(new { path, exported = ok, exists = fi.Exists, bytes = fi.Exists ? fi.Length : 0 });
        });

    [McpServerTool, Description("Save the open document to its own file with Document.Save() (UI thread). Refused with invalid_value, nothing written, when the document has no path (it was never saved: use e3db_save_copy) or its file name is mcp-base.demo3d or e3d-ci-base.demo3d (case-insensitive: the base documents are never overwritten). Returns JSON {path, saved, needs_save, bytes} read back after the save (saved is true when the file exists and was written by this call). Use this when the work should go back into the file the document was opened from. Do NOT use this to keep a named copy (use e3db_save_copy) or on a base document.")]
    public McpResult<string> E3dbSave() =>
        RunCaught(McpPermission.AllowSceneModification, app => {
            var d = app.Document;
            var path = d.Path;
            if (string.IsNullOrWhiteSpace(path))
                throw new ToolError(InvalidValue, "the document has no path (it was never saved): use e3db_save_copy. Nothing was written.");
            var file = Path.GetFileName(path);
            if (string.Equals(file, "mcp-base.demo3d", StringComparison.OrdinalIgnoreCase) || string.Equals(file, "e3d-ci-base.demo3d", StringComparison.OrdinalIgnoreCase))
                throw new ToolError(InvalidValue, $"{file} is a protected base document and is never overwritten: use e3db_save_copy. Nothing was written.");
            var startedUtc = DateTime.UtcNow;
            d.Save();
            var fi = new FileInfo(d.Path ?? path);
            bool? needsSave = null;
            try { needsSave = d.NeedsSave; } catch (Exception) { needsSave = null; }
            bool saved = fi.Exists && fi.LastWriteTimeUtc >= startedUtc.AddSeconds(-2);
            return Ok(new { path = d.Path ?? path, saved, needs_save = needsSave, bytes = fi.Exists ? fi.Length : 0 });
        });

    // ---- document lifecycle ----
    /// <summary>Delay between OpenDocument and the web server restart (F17b).</summary>
    const int ServerRestartDelayMs = 1500;
    // The service refuses open/new while there are unsaved AI changes (unsaved_ai_changes); these tools do not
    // re-check. Both replace the open document, so the in-app tools (which live in the document) are lost:
    // the service runs e3d_bridge ensure afterwards.

    [McpServerTool, Description("Open an existing .demo3d file, replacing the current document (UI thread). Unsaved changes in the current document are discarded: save a copy first (e3db_save_copy). path must be absolute, end in .demo3d and exist, else invalid_value and nothing is opened. Returns JSON {opened, path, name, server_restart_scheduled} read back from the new document; the web server is restarted on the UI thread 1.5 s after the open (Web Configuration is per document), so it is down for a few seconds. This bridge lives inside the old document and is lost on open: run e3d_bridge ensure afterwards.")]
    public McpResult<string> E3dbOpenDocument(
        [Description("Absolute Windows path of an existing .demo3d file.")] string path) =>
        RunCaught(McpPermission.AllowSceneModification, app => {
            if (string.IsNullOrWhiteSpace(path) || !path.EndsWith(".demo3d", StringComparison.OrdinalIgnoreCase)) throw new ToolError(InvalidValue, "path must end in .demo3d. Nothing was opened.");
            if (!Path.IsPathRooted(path)) throw new ToolError(InvalidValue, "path must be absolute. Nothing was opened.");
            if (!File.Exists(path)) throw new ToolError(InvalidValue, $"{path} does not exist. Nothing was opened.");
            app.OpenDocument(path, true, true);
            ScheduleServerRestart(app, ServerRestartDelayMs);
            var d = app.Document;
            return Ok(new { opened = true, path = d.Path, name = d.Name, server_restart_scheduled = true });
        });

    [McpServerTool, Description("Copy a template .demo3d to <Desktop>\\e3ddemos\\<name>.demo3d and open the copy, replacing the current document (UI thread). Web Configuration (MCP, protocol, server) is stored per document, so a copy of a good template keeps the web server; a new document does not. template is an absolute path, or a relative name/path resolved against <Desktop>\\e3ddemos and kept inside it (no '..'); .demo3d is added when missing; it must exist (default <Desktop>\\e3ddemos\\e3d-ci-base.demo3d). name is a bare file name; 'mcp-base' is always refused. Refuses if the target exists unless overwrite=true; on any refusal nothing is copied or opened. Unsaved changes in the current document are discarded: save a copy first (e3db_save_copy). Returns JSON {opened, path, name, template, server_restart_scheduled} read back from the new document; the web server is restarted on the UI thread 1.5 s after the open, so it is down for a few seconds. This bridge lives inside the old document and is lost on open: run e3d_bridge ensure afterwards.")]
    public McpResult<string> E3dbOpenCopy(
        [Description("Bare file name without extension, e.g. 'loop-v2'.")] string name,
        [Description("Absolute path of the template .demo3d, or a name/path relative to <Desktop>\\e3ddemos (.demo3d added when missing). Default <Desktop>\\e3ddemos\\e3d-ci-base.demo3d.")] string template = null,
        bool overwrite = false) =>
        RunCaught(McpPermission.AllowSceneModification, app => {
            var target = ResolveDemoPath(name);
            var tmpl = ResolveTemplatePath(template);
            if (!File.Exists(tmpl)) throw new ToolError(InvalidValue, $"template {tmpl} does not exist. Nothing was opened.");
            if (string.Equals(Path.GetFullPath(tmpl), Path.GetFullPath(target), StringComparison.OrdinalIgnoreCase))
                throw new ToolError(InvalidValue, "template and target are the same file. Nothing was opened.");
            if (File.Exists(target) && !overwrite) throw new ToolError(InvalidValue, $"{target} exists (pass overwrite=true). Nothing was opened.");
            Directory.CreateDirectory(Path.GetDirectoryName(target));
            File.Copy(tmpl, target, overwrite);
            app.OpenDocument(target, true, true);
            ScheduleServerRestart(app, ServerRestartDelayMs);
            var d = app.Document;
            return Ok(new { opened = true, path = d.Path, name = d.Name, template = tmpl, server_restart_scheduled = true });
        });

    [McpServerTool, Description("Replace the current document with a new empty one (UI thread). Unsaved changes are discarded: save a copy first (e3db_save_copy). Returns JSON {created, name} read back from the new document. This bridge lives inside the old document and is lost: run e3d_bridge ensure afterwards.")]
    public McpResult<string> E3dbNewDocument() =>
        RunCaught(McpPermission.AllowSceneModification, app => {
            app.NewDocument();
            return Ok(new { created = true, name = app.Document.Name });
        });

    // ---- tanks and pipes (PRD 0020) ----
    // The Tanks and Pipes (T&P) plugin is not in the reference assemblies and two versions can be loaded at once, so its
    // types are found at run time and used by reflection only (no compile-time reference, no late-bound dynamic calls).
    // Connector, Visual and Document are Demo3D.Core types and are used typed.

    const string TpNamespace = "Demo3D.Components.TanksAndPipes";
    /// <summary>Default for connect's max_new_visuals: a 15-30 m direct run adds 44-78 visuals (spike), so 200 flags a runaway.</summary>
    const int TpDefaultMaxNewVisuals = 200;

    /// <summary>True when the visual's native object is a T&amp;P part (its type is in the T&amp;P namespace).</summary>
    static bool IsTpPart(Visual v) {
        var ns = v.NativeObject?.GetType().Namespace;
        return ns != null && (ns == TpNamespace || ns.StartsWith(TpNamespace + ".", StringComparison.Ordinal));
    }

    /// <summary>The T&amp;P assembly and where it was found: the assembly of the first visual whose native object is a T&amp;P part
    /// ("visual"), else the highest-version loaded assembly named TanksAndPipes ("appdomain"), else (null, null).</summary>
    static (Assembly asm, string source) FindTpAssembly(IBuilder app) {
        foreach (var v in app.Document.Visuals) {
            try { if (IsTpPart(v)) return (v.NativeObject.GetType().Assembly, "visual"); } catch (Exception) { }
        }
        var loaded = AppDomain.CurrentDomain.GetAssemblies()
            .Where(a => string.Equals(a.GetName().Name, "TanksAndPipes", StringComparison.Ordinal))
            .OrderByDescending(a => a.GetName().Version).FirstOrDefault();
        return loaded != null ? (loaded, "appdomain") : (null, null);
    }

    static Assembly RequireTpAssembly(IBuilder app) =>
        FindTpAssembly(app).asm ?? throw new ToolError(InvalidValue, "Tanks and Pipes is not loaded. Nothing was changed.");

    static Type[] LoadableTypes(Assembly a) {
        try { return a.GetTypes(); }
        catch (ReflectionTypeLoadException e) { return e.Types.Where(t => t != null).ToArray(); }
    }

    /// <summary>A Toolbar built with the IBuilder (the T&amp;P constructor takes the application).</summary>
    static object NewTpToolbar(IBuilder app, Assembly tp) {
        var type = LoadableTypes(tp).FirstOrDefault(t => t.Name == "Toolbar" && t.Namespace != null && t.Namespace.StartsWith(TpNamespace, StringComparison.Ordinal))
            ?? throw new ToolError(AppNotResponding, $"{tp.GetName().Name} {tp.GetName().Version} has no Toolbar type.");
        var ctor = type.GetConstructors(BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance)
            .FirstOrDefault(c => { var p = c.GetParameters(); return p.Length == 1 && p[0].ParameterType.IsInstanceOfType(app); })
            ?? throw new ToolError(AppNotResponding, $"{type.FullName} has no constructor taking the IBuilder.");
        return ctor.Invoke(new object[] { app });
    }

    static MethodInfo FindCreateConnection(Type toolbar) =>
        toolbar.GetMethods(BindingFlags.Public | BindingFlags.Instance).FirstOrDefault(m => {
            var p = m.GetParameters();
            return m.Name == "CreateConnection" && p.Length == 3 && p[0].ParameterType == typeof(bool)
                && typeof(Visual).IsAssignableFrom(p[1].ParameterType) && typeof(Visual).IsAssignableFrom(p[2].ParameterType);
        }) ?? throw new ToolError(AppNotResponding, $"{toolbar.FullName} has no CreateConnection(bool, Visual, Visual).");

    static Visual TpVisual(IBuilder app, string name, string argName) {
        if (string.IsNullOrWhiteSpace(name)) throw new ToolError(InvalidValue, $"{argName} is required for this action. Nothing was changed.");
        return FindV(app, name) ?? throw new ToolError(UnknownArgument, $"Visual '{name}' not found. Use find_visual or enumerate_document to get the exact name. Nothing was changed.");
    }

    static string[] TpAssemblyVersions() =>
        AppDomain.CurrentDomain.GetAssemblies()
            .Where(a => string.Equals(a.GetName().Name, "TanksAndPipes", StringComparison.Ordinal))
            .Select(a => a.GetName().Version?.ToString()).OrderBy(s => s, StringComparer.Ordinal).ToArray();

    static object[] ConnectorRows(Visual v) =>
        v.Connectors.Select(c => (object)new {
            name = c.Name,
            world_center = Vec(c.WorldCenter),
            world_normal = Vec(c.WorldNormal),
            connected_to = ConnectedToText(c),
            enabled = c.Enabled,
        }).ToArray();

    /// <summary>"Visual.Connector" of the connector this one is joined to, or null when it is free.</summary>
    static string ConnectedToText(Connector c) {
        try {
            if (!c.IsConnected) return null;
            var other = c.ConnectedTo;
            return other == null ? null : $"{other.Parent?.Name}.{other.Name}";
        } catch (Exception) { return null; }
    }

    static string TpNativeType(Visual v) => v.NativeObject?.GetType().FullName ?? v.GetType().Name;

    [McpServerTool, Description("Tanks and Pipes (T&P) parts through reflection: one tool, action is info | place | connect | mount | conns | list (UI thread). info -> {found, assembly_version, loaded_versions[], source: 'visual'|'appdomain'|null}; the T&P assembly is that of the first visual whose native object is in Demo3D.Components.TanksAndPipes, else the highest-version loaded TanksAndPipes; none loaded is invalid_value 'Tanks and Pipes is not loaded' for connect and list. place {visual, base:'(x,y,z)'} moves the visual so the centre of the bottom face of its world bounding box is at base; returns {visual, location, bounds_min, bounds_max} read back. connect {from, to, allow_from[], allow_to[], max_new_visuals} joins two T&P parts with one Toolbar.CreateConnection(true, from, to) call (the axis router is never used and there is no argument that reaches it): refused with invalid_value, nothing done, when the app is running or the document time is above zero (connect only in the reset state), when a visual is not a T&P part, or when an allow list is empty, names a connector the part does not have or one that is already connected; it sets Connector.Enabled=false on every connector of the two parts not in its allow list for the one call and restores every value it changed; returns {from, to, new_visuals, visual_count_before, visual_count_after, pipes[], valves[], from_connector, to_connector, rule_ok, runaway, ms} (rule_ok: both used connectors are in the allow lists; runaway: new_visuals > max_new_visuals, default 200). mount {component, pipe, fraction} parents the component to the pipe segment, puts it fraction (0..1) from the pipe's Start to End connector and copies the pipe's WorldRotationDegrees onto it; returns {component, pipe, location, rotation, pipe_rotation, parent} read back. conns {visual} -> [{name, world_center, world_normal, connected_to, enabled}]. list {prefix?} -> [{name, native_type, parent}] of every T&P visual (name starting with prefix when given) plus the pipes and valves parented under them. Use this when building or checking a Tanks and Pipes plant. Do NOT use this for primitives or other parts (use add_catalog_item, e3db_set_many), and do NOT write T&P numbers through e3db_set_many (it converts display units; use modify_visual, SI).")]
    public McpResult<string> E3dbTp(
        [Description("info | place | connect | mount | conns | list.")] string action,
        [Description("place, conns: the visual name.")] string visual = null,
        [Description("place: world position '(x,y,z)' in metres for the centre of the bottom face.")] string @base = null,
        [Description("connect: the source part name.")] string @from = null,
        [Description("connect: the destination part name.")] string to = null,
        [Description("connect: connector names of the source part that may be used.")] string[] allow_from = null,
        [Description("connect: connector names of the destination part that may be used.")] string[] allow_to = null,
        [Description("connect: runaway threshold for the visuals one call may add (default 200).")] int max_new_visuals = TpDefaultMaxNewVisuals,
        [Description("mount: the component to mount.")] string component = null,
        [Description("mount: the pipe segment to mount it on.")] string pipe = null,
        [Description("mount: 0..1 from the pipe Start to End connector.")] double fraction = 0.5,
        [Description("list: only visuals whose name starts with this.")] string prefix = null) =>
        RunCaught(McpPermission.AllowSceneModification, app => {
            switch ((action ?? "").Trim().ToLowerInvariant()) {
                case "info": return TpInfo(app);
                case "place": return TpPlace(app, visual, @base);
                case "connect": return TpConnect(app, @from, to, allow_from, allow_to, max_new_visuals);
                case "mount": return TpMount(app, component, pipe, fraction);
                case "conns": return Ok(ConnectorRows(TpVisual(app, visual, "visual")));
                case "list": return TpList(app, prefix);
                default: throw new ToolError(InvalidValue, $"Unknown action '{action}'. action is one of: info, place, connect, mount, conns, list. Nothing was changed.");
            }
        });

    static McpResult<string> TpInfo(IBuilder app) {
        var (asm, source) = FindTpAssembly(app);
        return Ok(new { found = asm != null, assembly_version = asm?.GetName().Version?.ToString(), loaded_versions = TpAssemblyVersions(), source });
    }

    static McpResult<string> TpPlace(IBuilder app, string visual, string @base) {
        var v = TpVisual(app, visual, "visual");
        if (string.IsNullOrWhiteSpace(@base)) throw new ToolError(InvalidValue, "base is required for place ('(x,y,z)' in metres). Nothing was changed.");
        var target = ParseVec(@base, "base");
        var box = v.WorldBoundingBox;
        var bottom = new Vector3((box.Minimum.X + box.Maximum.X) / 2f, box.Minimum.Y, (box.Minimum.Z + box.Maximum.Z) / 2f);
        v.WorldLocation = v.WorldLocation + (target - bottom);
        var after = v.WorldBoundingBox;
        return Ok(new { visual = v.Name, location = Vec(v.WorldLocation), bounds_min = Vec(after.Minimum), bounds_max = Vec(after.Maximum) });
    }

    static McpResult<string> TpConnect(IBuilder app, string fromName, string toName, string[] allowFrom, string[] allowTo, int maxNew) {
        var d = app.Document;
        if (app.Running || d.Time > 0)
            throw new ToolError(InvalidValue, "connect only in the reset state: the app is running or the document time is above zero. Reset first (e3db_reset_safe). Nothing was done.");
        if (maxNew < 0) throw new ToolError(InvalidValue, "max_new_visuals must be 0 or more. Nothing was done.");
        var tp = RequireTpAssembly(app);
        var fv = TpVisual(app, fromName, "from");
        var tv = TpVisual(app, toName, "to");
        if (ReferenceEquals(fv, tv)) throw new ToolError(InvalidValue, "from and to must be two different parts. Nothing was done.");
        foreach (var p in new[] { fv, tv })
            if (!IsTpPart(p)) throw new ToolError(InvalidValue, $"'{p.Name}' is not a Tanks and Pipes part. Nothing was done.");
        CheckAllow(fv, allowFrom, "allow_from");
        CheckAllow(tv, allowTo, "allow_to");

        var toolbar = NewTpToolbar(app, tp);
        var CreateConnectionMethod = FindCreateConnection(toolbar.GetType());
        var before = new HashSet<Visual>(d.Visuals);
        int countBefore = before.Count;
        var wasConnected = new HashSet<Connector>(fv.Connectors.Concat(tv.Connectors).Where(c => c.IsConnected));
        var changed = new List<(Connector c, bool was)>();
        var sw = System.Diagnostics.Stopwatch.StartNew();
        try {
            DisableOutside(fv, allowFrom, changed);
            DisableOutside(tv, allowTo, changed);
            CreateConnectionMethod.Invoke(toolbar, new object[] { true, fv, tv });
        } finally {
            foreach (var (c, was) in changed) { try { c.Enabled = was; } catch (Exception) { } }
        }
        sw.Stop();

        var added = d.Visuals.Where(x => !before.Contains(x)).ToList();
        var pipes = added.Where(x => TpTypeHas(x, "Pipe") && !TpTypeHas(x, "Valve")).Select(x => x.Name).ToList();
        var valves = added.Where(x => TpTypeHas(x, "Valve")).Select(x => x.Name).ToList();
        var usedFrom = fv.Connectors.FirstOrDefault(c => c.IsConnected && !wasConnected.Contains(c))?.Name;
        var usedTo = tv.Connectors.FirstOrDefault(c => c.IsConnected && !wasConnected.Contains(c))?.Name;
        bool ruleOk = usedFrom != null && usedTo != null
            && (allowFrom == null || allowFrom.Contains(usedFrom, StringComparer.Ordinal))
            && (allowTo == null || allowTo.Contains(usedTo, StringComparer.Ordinal));
        return Ok(new {
            from = fv.Name, to = tv.Name,
            new_visuals = added.Count, visual_count_before = countBefore, visual_count_after = d.Visuals.Count(),
            pipes, valves, from_connector = usedFrom, to_connector = usedTo,
            rule_ok = ruleOk, runaway = added.Count > maxNew, ms = sw.ElapsedMilliseconds,
        });
    }

    static bool TpTypeHas(Visual v, string word) => (v.NativeObject?.GetType().Name ?? v.GetType().Name).IndexOf(word, StringComparison.OrdinalIgnoreCase) >= 0;

    /// <summary>Refuse (nothing done) an allow list that is empty, names a connector the part does not have, or names one already connected. Null means no restriction.</summary>
    static void CheckAllow(Visual part, string[] allow, string argName) {
        if (allow == null) return;
        if (allow.Length == 0) throw new ToolError(InvalidValue, $"{argName} is empty: no connector could be used. Omit it to allow every free connector. Nothing was done.");
        foreach (var name in allow) {
            var c = part.Connectors.FirstOrDefault(x => string.Equals(x.Name, name, StringComparison.Ordinal))
                ?? throw new ToolError(InvalidValue, $"{argName} names '{name}', which '{part.Name}' does not have. Its connectors: [{string.Join(", ", part.Connectors.Select(x => x.Name))}]. Nothing was done.");
            if (c.IsConnected) throw new ToolError(InvalidValue, $"{argName} names '{name}' of '{part.Name}', which is already connected. Nothing was done.");
        }
    }

    /// <summary>Disable every enabled connector of the part that is not in the allow list, recording each one changed so it can be restored.</summary>
    static void DisableOutside(Visual part, string[] allow, List<(Connector c, bool was)> changed) {
        if (allow == null) return;
        foreach (var c in part.Connectors) {
            if (allow.Contains(c.Name, StringComparer.Ordinal) || !c.Enabled) continue;
            changed.Add((c, c.Enabled));
            c.Enabled = false;
        }
    }

    static McpResult<string> TpMount(IBuilder app, string component, string pipe, double fraction) {
        var comp = TpVisual(app, component, "component");
        var seg = TpVisual(app, pipe, "pipe");
        if (ReferenceEquals(comp, seg)) throw new ToolError(InvalidValue, "component and pipe must be two different visuals. Nothing was changed.");
        if (double.IsNaN(fraction) || fraction < 0 || fraction > 1) throw new ToolError(InvalidValue, "fraction must be between 0 and 1. Nothing was changed.");
        var start = seg.Connectors.FirstOrDefault(c => c.Name == "Start") ?? throw new ToolError(InvalidValue, $"'{seg.Name}' has no Start connector (is it a pipe segment?). Nothing was changed.");
        var end = seg.Connectors.FirstOrDefault(c => c.Name == "End") ?? throw new ToolError(InvalidValue, $"'{seg.Name}' has no End connector (is it a pipe segment?). Nothing was changed.");
        var a = start.WorldCenter; var b = end.WorldCenter;
        float f = (float)fraction;
        comp.Parent = seg;
        comp.WorldRotationDegrees = seg.WorldRotationDegrees;
        comp.WorldLocation = new Vector3(a.X + (b.X - a.X) * f, a.Y + (b.Y - a.Y) * f, a.Z + (b.Z - a.Z) * f);
        return Ok(new { component = comp.Name, pipe = seg.Name, location = Vec(comp.WorldLocation), rotation = Vec(comp.WorldRotationDegrees), pipe_rotation = Vec(seg.WorldRotationDegrees), parent = comp.Parent?.Name });
    }

    static McpResult<string> TpList(IBuilder app, string prefix) {
        RequireTpAssembly(app);
        var all = app.Document.Visuals.ToList();
        var roots = new HashSet<Visual>(all.Where(v => IsTpPart(v) && (string.IsNullOrEmpty(prefix) || (v.Name != null && v.Name.StartsWith(prefix, StringComparison.Ordinal)))));
        var rows = new List<object>();
        foreach (var v in all) {
            bool under = false;
            for (var p = v.Parent; p != null && !under; p = p.Parent) under = roots.Contains(p);
            if (!roots.Contains(v) && !under) continue;
            rows.Add(new { name = v.Name, native_type = TpNativeType(v), parent = v.Parent?.Name });
        }
        return Ok(rows);
    }

    // ---- end tanks and pipes ----

    // ---- lamps ----

    /// <summary>Lit-property hooks already attached in this process, so a repeated call never adds a second listener (PRD 0016).</summary>
    static readonly System.Runtime.CompilerServices.ConditionalWeakTable<Demo3D.Utilities.CustomProperty, object> LitHooked = new();

    const string LitProperty = "Lit";
    const string LitTargetProperty = "LitTarget";
    const string LampHookName = "CustomProperty.UpdatedScript.NativeListeners + persisted LitTarget";

    /// <summary>Attach the Lit hook for one lamp pair: a change of <c>Lit</c> sets <c>Visible</c> of <paramref name="lit"/>. True when a listener was added now.</summary>
    static bool AttachLitHook(Visual body, Visual lit) {
        var cp = body.GetCustomProperty(LitProperty) ?? throw new ToolError(AppNotResponding, $"'{body.Name}' has no custom property {LitProperty} to hook.");
        var script = cp.UpdatedScript ?? throw new ToolError(AppNotResponding, $"custom property {LitProperty} on '{body.Name}' has no UpdatedScript hook in this Emulate3D build.");
        if (LitHooked.TryGetValue(cp, out _)) return false;
        var visible = TypeDescriptor.GetProperties(lit).Find("Visible", false) ?? throw new ToolError(AppNotResponding, $"'{lit.Name}' has no Visible property.");
        script.NativeListeners += (Visual _, object _, object _) => {
            try { visible.SetValue(lit, Convert.ToBoolean(body.GetCustomPropertyValue(LitProperty), Inv)); } catch (Exception) { }
        };
        LitHooked.Add(cp, new object());
        return true;
    }

    /// <summary>Re-attach the Lit hook of every lamp pair saved in the document (a persisted LitTarget names the lit visual).</summary>
    static void ReattachLampHooks(IBuilder app) {
        foreach (var v in app.Document.Visuals.ToList()) {
            try {
                if (!v.HasCustomProperty(LitProperty) || !v.HasCustomProperty(LitTargetProperty)) continue;
                var lit = FindV(app, Convert.ToString(v.GetCustomPropertyValue(LitTargetProperty), Inv));
                if (lit != null) AttachLitHook(v, lit);
            } catch (Exception) { }
        }
    }

    [McpServerTool, Description("Make a lamp bindable: add the custom property Lit (bool, false) to visual and make every change of Lit set Visible of the visual lit (a PLC can then drive the lamp through a binding on visual.Lit with no tool call). The hook is the custom property's UpdatedScript listener plus a persisted LitTarget property naming the lit visual, so it is rebuilt when the bridge runs after the document is opened; it is named in the reply. Sets lit.Visible once from the current Lit value. Idempotent: a second call on the same pair changes nothing and replies already_wired=true. Returns JSON {visual, lit, property, value, lit_visible, hook, already_wired}, read back. An unknown visual is refused with unknown_argument and nothing is added. Use this after building the lit and body primitives of a lamp. Do NOT use this to bind the tag (use bind_properties, then e3db_binding_access).")]
    public McpResult<string> E3dbLampWire(
        [Description("Visual that gets the Lit property (the lamp body).")] string visual,
        [Description("Visual whose Visible follows Lit (the lit shell).")] string lit) =>
        RunCaught(McpPermission.AllowSceneModification, app => {
            var v = FindV(app, visual) ?? throw new ToolError(UnknownArgument, $"Visual '{visual}' not found. Use find_visual or enumerate_document to get the exact name. Nothing was written.");
            var l = FindV(app, lit) ?? throw new ToolError(UnknownArgument, $"Visual '{lit}' not found. Use find_visual or enumerate_document to get the exact name. Nothing was written.");
            if (ReferenceEquals(v, l)) throw new ToolError(InvalidValue, "visual and lit must be two different visuals. Nothing was written.");
            var visibleProp = TypeDescriptor.GetProperties(l).Find("Visible", false) ?? throw new ToolError(InvalidValue, $"'{l.Name}' ({l.GetType().Name}) has no Visible property. Nothing was written.");
            if (visibleProp.IsReadOnly) throw new ToolError(ReadonlyProperty, $"'{l.Name}.Visible' is read-only. Nothing was written.");
            bool hadLit = v.HasCustomProperty(LitProperty);
            if (hadLit && !(v.GetCustomPropertyValue(LitProperty) is bool)) throw new ToolError(InvalidValue, $"'{v.Name}' already has a custom property {LitProperty} that is not a bool. Nothing was written.");
            string target = hadLit && v.HasCustomProperty(LitTargetProperty) ? Convert.ToString(v.GetCustomPropertyValue(LitTargetProperty), Inv) : null;
            if (target != null && !string.Equals(target, l.Name, StringComparison.Ordinal))
                throw new ToolError(InvalidValue, $"'{v.Name}' is already wired to '{target}', not '{l.Name}'. Nothing was written.");
            bool already = hadLit && target != null;
            if (!hadLit) v.AddCustomProperty(LitProperty, typeof(bool), false, $"Lamp lit state (PRD 0016): a change sets Visible of {l.Name}.");
            if (!v.HasCustomProperty(LitTargetProperty)) v.AddCustomProperty(LitTargetProperty, typeof(string), l.Name, "Visual whose Visible follows Lit (PRD 0016).");
            else v.SetCustomPropertyValue(LitTargetProperty, l.Name);
            AttachLitHook(v, l);
            bool value = Convert.ToBoolean(v.GetCustomPropertyValue(LitProperty), Inv);
            if (!already) visibleProp.SetValue(l, value);
            bool litVisible = Convert.ToBoolean(visibleProp.GetValue(l), Inv);
            return Ok(new { visual = v.Name, lit = l.Name, property = LitProperty, value, lit_visible = litVisible, hook = LampHookName, already_wired = already });
        });

    // ---- tag servers ----

    [McpServerTool, Description("Set a tag server's protocol address (add_server creates servers with an empty address). Examples: builtintag://, logixecho://localhost/<controller>/<chassis>, logix://host/backplane/0, opc.tcp://host:4840, modbus://host, mqtt://host. Server must be disconnected. For logixecho:// it also sets LogixEchoConnectionProperties.OperatingMode (echoOperatingMode, default Scheduled; Synchronized stalls with 'Invalid mode' while the server claims Connected). Returns JSON {server, address, protocol, state, echo_operating_mode} read back from the server; echo_operating_mode is null for non-Echo addresses.")]
    public McpResult<string> E3dbConfigureServer(
        string serverName,
        string address,
        [Description("Echo only: LogixEchoConnectionProperties.OperatingMode name, default Scheduled.")] string echoOperatingMode = "Scheduled") =>
        RunCaught(McpPermission.AllowConnectionsWrite, app => {
            var s = app.Document.Connections.FindServer(serverName) ?? throw new ToolError(UnknownArgument, $"server '{serverName}' not found. Nothing was written.");
            var cfg = s.Configuration ?? throw new ToolError(AppNotResponding, $"server '{serverName}' has no Configuration object. Nothing was written.");
            var addrProp = cfg.GetType().GetProperty("Address") ?? throw new ToolError(AppNotResponding, $"server '{serverName}' configuration {cfg.GetType().Name} has no Address property. Nothing was written.");
            object a = addrProp.GetValue(cfg) ?? throw new ToolError(AppNotResponding, $"server '{serverName}' configuration has a null Address object. Nothing was written.");
            var t = a.GetType();
            var inner = t.GetProperty("Address") ?? throw new ToolError(AppNotResponding, $"address object {t.Name} has no Address property. Nothing was written.");
            bool echo = address != null && address.StartsWith("logixecho://", StringComparison.OrdinalIgnoreCase);
            // PRD 0016: a new server has no Echo properties until an Echo address has been parsed, so for Echo the address is
            // written FIRST, Configuration is re-read, and only then is OperatingMode looked up. A refusal after the write
            // puts the previous address back, confirms it, and says so.
            object previous = inner.GetValue(a);
            inner.SetValue(a, address);
            string mode = null;
            if (echo) {
                string Restore() {
                    try {
                        var (ra, rinner) = ReadAddress(s.Configuration);
                        rinner.SetValue(ra, previous);
                        var now = rinner.GetValue(ra);
                        return Equals(now, previous) || (now?.ToString() ?? "") == (previous?.ToString() ?? "")
                            ? $"The address was restored to '{previous}' and read back."
                            : $"The address could NOT be confirmed as restored: the previous address was '{previous}' and it now reads '{now}'.";
                    } catch (Exception re) { return $"The address could NOT be restored (previous address '{previous}'): {re.GetBaseException().Message}."; }
                }
                var cfg2 = s.Configuration ?? throw new ToolError(AppNotResponding, $"server '{serverName}' has no Configuration object after the address was written. {Restore()}");
                var (modeOwner, modeProp) = FindEchoOperatingMode(cfg2);
                if (modeProp == null) throw new ToolError(InvalidValue, $"server '{serverName}' has no LogixEchoConnectionProperties.OperatingMode after the address was written (configuration {cfg2.GetType().Name}). {Restore()}");
                var modeName = string.IsNullOrWhiteSpace(echoOperatingMode) ? "Scheduled" : echoOperatingMode.Trim();
                object modeValue;
                try { modeValue = modeProp.Converter.ConvertFromInvariantString(modeName); }
                catch (Exception e) { throw new ToolError(InvalidValue, $"echoOperatingMode '{modeName}' is not a valid OperatingMode: {e.GetBaseException().Message}. {Restore()}"); }
                modeProp.SetValue(modeOwner, modeValue);
                mode = FormatValue(modeProp.GetValue(modeOwner));
            }
            var (a3, inner3) = ReadAddress(s.Configuration ?? cfg);
            return Ok(new { server = serverName, address = inner3.GetValue(a3)?.ToString(), protocol = a3.GetType().GetProperty("Protocol")?.GetValue(a3)?.ToString(), state = s.State.ToString(), echo_operating_mode = mode });
        });

    /// <summary>The Address object of a server configuration and its inner Address property (PRD 0016: read again after an Echo address is written).</summary>
    static (object address, PropertyInfo inner) ReadAddress(object cfg) {
        var addrProp = cfg?.GetType().GetProperty("Address") ?? throw new ToolError(AppNotResponding, "server configuration has no Address property.");
        object a = addrProp.GetValue(cfg) ?? throw new ToolError(AppNotResponding, "server configuration has a null Address object.");
        var inner = a.GetType().GetProperty("Address") ?? throw new ToolError(AppNotResponding, $"address object {a.GetType().Name} has no Address property.");
        return (a, inner);
    }

    /// <summary>Find the OperatingMode property of LogixEchoConnectionProperties: on the configuration itself or inside its Connection property bags (TypeDescriptor, two levels).</summary>
    static (object owner, PropertyDescriptor prop) FindEchoOperatingMode(object cfg) {
        var found = new List<(object owner, PropertyDescriptor prop)>();
        void Probe(object o, int depth) {
            if (o == null || o is string || o.GetType().IsPrimitive || o.GetType().IsEnum) return;
            PropertyDescriptorCollection pds;
            try { pds = TypeDescriptor.GetProperties(o); } catch { return; }
            var mode = pds.Find("OperatingMode", false);
            if (mode != null) found.Add((o, mode));
            if (depth <= 0) return;
            foreach (PropertyDescriptor pd in pds) {
                if (!pd.Name.Contains("Connection") && !pd.PropertyType.Name.Contains("Connection")) continue;
                object v; try { v = pd.GetValue(o); } catch { continue; }
                Probe(v, depth - 1);
                if (v is System.Collections.IEnumerable en && !(v is string)) foreach (var item in en) Probe(item, depth - 1);
            }
        }
        Probe(cfg, 2);
        var best = found.FirstOrDefault(f => f.owner.GetType().Name.Contains("LogixEcho"));
        return best.owner != null ? best : (found.Count > 0 ? found[0] : (null, null));
    }

    static IServer RequireServer(IBuilder app, string serverName, string tail) =>
        app.Document.Connections.FindServer(serverName) ?? throw new ToolError(UnknownArgument, $"server '{serverName}' not found.{tail}");

    [McpServerTool, Description("Set the access direction of the binding(s) of visual.property to a tag on a tag server. access is ReadFromPLC (the PLC drives the property: lamps, command outputs) or WriteToPLC; anything else is invalid_value and nothing is written. The server must be Disconnected (else invalid_value, nothing written). The bindings are found with Connections.FindAllBindings on the tag's server item, filtered to the visual and property; none found is unknown_argument. Returns JSON {server, tag, visual, property, access, custom} with access read back from the binding and custom true when the property is a custom property of the visual. Use this after bind_properties, because bind_properties gives a custom property WriteToPLC. Do NOT use this while the server is connected.")]
    public McpResult<string> E3dbBindingAccess(
        string serverName,
        string tagName,
        string visual,
        string property,
        [Description("ReadFromPLC or WriteToPLC.")] string access) =>
        RunCaught(McpPermission.AllowConnectionsWrite, app => {
            Demo3D.PLC.Comms.AccessRights want;
            if (access == "ReadFromPLC") want = Demo3D.PLC.Comms.AccessRights.ReadFromPLC;
            else if (access == "WriteToPLC") want = Demo3D.PLC.Comms.AccessRights.WriteToPLC;
            else throw new ToolError(InvalidValue, $"access must be ReadFromPLC or WriteToPLC (got '{access}'). Nothing was written.");
            var s = RequireServer(app, serverName, " Nothing was written.");
            if (s.State != ConnectedState.Disconnected) throw new ToolError(InvalidValue, $"server '{serverName}' is {s.State}; disconnect it first (access can only be changed while Disconnected). Nothing was written.");
            var v = FindV(app, visual) ?? throw new ToolError(UnknownArgument, $"Visual '{visual}' not found. Nothing was written.");
            var item = s[tagName] ?? throw new ToolError(UnknownArgument, $"tag '{tagName}' not loaded on '{serverName}'. Nothing was written.");
            var hits = app.Document.Connections.FindAllBindings(item).Where(b => BindingTargets(b, v, property)).ToList();
            if (hits.Count == 0) throw new ToolError(UnknownArgument, $"no binding of {v.Name}.{property} to tag '{tagName}' on '{serverName}'. Bind it first (bind_properties). Nothing was written.");
            foreach (var b in hits) b.AccessRights = want;
            var readBack = hits.Select(b => b.AccessRights.ToString()).Distinct().ToList();
            return Ok(new { server = serverName, tag = tagName, visual = v.Name, property = property, access = string.Join(",", readBack), custom = v.HasCustomProperty(property) });
        });

    /// <summary>True when the binding's bindable items include <paramref name="property"/> of <paramref name="v"/>.</summary>
    static bool BindingTargets(Binding b, Visual v, string property) {
        var items = (b.Expression?.BindableItems ?? Array.Empty<BindableItem>()).Concat(b.Expression?.BoundItems ?? Array.Empty<BindableItem>());
        return items.Any(i => i != null && ReferenceEquals(i.Visual, v) && (string.Equals(i.PropertyName, property, StringComparison.Ordinal) || string.Equals(i.BindingName, property, StringComparison.Ordinal)));
    }

    [McpServerTool, Description("Load tags on a tag server through IServer.LoadItem (the upstream load_tags path is not used). Returns JSON {server, state, tags:[{tag, loaded, error}]}; loaded is read back from the server (a null item means not loaded). Do NOT load TIMER/COUNTER/UDT tags: they break connect with 'Invalid offset' (the service refuses these).")]
    public McpResult<string> E3dbLoadTags(string serverName, [Description("Tag names.")] string[] tags) =>
        RunCaught(McpPermission.AllowConnectionsWrite, app => {
            var s = RequireServer(app, serverName, " Nothing was written.");
            var rows = new List<object>();
            foreach (var n in tags ?? Array.Empty<string>()) {
                string err = null;
                try { s.LoadItem(n); } catch (Exception e) { err = e.GetBaseException().Message; }
                rows.Add(new { tag = n, loaded = s[n] != null, error = err });
            }
            return Ok(new { server = serverName, state = s.State.ToString(), tags = rows });
        });

    [McpServerTool, Description("Unload tags from a tag server through IServer.UnloadItem (upstream unload_tags is a no-op that answers 'loaded'). Returns JSON {server, state, tags:[{tag, loaded, error}]}; loaded is read back, so loaded=false means the unload took effect.")]
    public McpResult<string> E3dbUnloadTags(string serverName, [Description("Tag names.")] string[] tags) =>
        RunCaught(McpPermission.AllowConnectionsWrite, app => {
            var s = RequireServer(app, serverName, " Nothing was written.");
            var rows = new List<object>();
            foreach (var n in tags ?? Array.Empty<string>()) {
                string err = null;
                try { var it = s[n]; if (it != null) s.UnloadItem(it); } catch (Exception e) { err = e.GetBaseException().Message; }
                rows.Add(new { tag = n, loaded = s[n] != null, error = err });
            }
            return Ok(new { server = serverName, state = s.State.ToString(), tags = rows });
        });

    [McpServerTool, Description("Read the live values of loaded tags on a tag server (server must be connected for live values). Returns JSON {server, state, time, tags:{name: value|null}}; null means the tag is not loaded.")]
    public McpResult<string> E3dbReadTags(string serverName, [Description("Tag names.")] string[] tags) =>
        RunCaught(McpPermission.AllowConnectionsRead, app => {
            var s = app.Document.Connections.FindServer(serverName) ?? throw new ToolError(UnknownArgument, $"server '{serverName}' not found.");
            var values = new Dictionary<string, string>();
            foreach (var n in tags ?? Array.Empty<string>()) { var it = s[n]; values[n] = it == null ? null : FormatValue(it.Value); }
            return Ok(new { server = serverName, state = s.State.ToString(), time = app.Document.Time, tags = values });
        });

    [McpServerTool, Description("Write a tag value through to the controller with IServer.Write (the old local-only ForceServerItemValue never reached the PLC). Value is parsed to the tag's current value type. The write is asynchronous: read the tag back afterwards (e3db_read_tags) to verify. Returns JSON {server, tag, written, requested, type}. Fails with app_not_responding if this Emulate3D build has no usable IServer.Write.")]
    public McpResult<string> E3dbForceTag(string serverName, string tag, string value) =>
        RunCaught(McpPermission.AllowConnectionsWrite, app => {
            var s = RequireServer(app, serverName, " Nothing was written.");
            var it = s[tag] ?? throw new ToolError(TagNotFound, $"tag '{tag}' not loaded on '{serverName}'. Nothing was written.");
            object cur = it.Value; object v = value;
            if (cur != null && cur.GetType() != typeof(string)) {
                try { v = Convert.ChangeType(value, cur.GetType(), Inv); }
                catch (Exception e) { throw new ToolError(InvalidValue, $"cannot convert '{value}' to {cur.GetType().Name}: {e.Message}. Nothing was written."); }
            }
            ServerWrite(s, it, v);
            return Ok(new { server = serverName, tag, written = true, requested = FormatValue(v), type = v?.GetType().Name });
        });

    /// <summary>
    /// Call the server's public Write(IReadOnlyList&lt;T&gt;) with one (item, value) update. The element type T is not
    /// visible at compile time (IServer exposes no Write), so it is discovered by reflection; a missing method or an
    /// element type we cannot construct is a typed error and nothing is written. A returned Task is not awaited
    /// (blocking the UI thread could deadlock); the caller verifies by reading back.
    /// </summary>
    static void ServerWrite(IServer s, ServerItem it, object v) {
        var type = s.GetType();
        var candidates = type.GetMethods(BindingFlags.Public | BindingFlags.Instance)
            .Concat(type.GetInterfaces().SelectMany(i => i.GetMethods()))
            .Where(m => m.Name == "Write" && m.GetParameters().Length == 1);
        foreach (var m in candidates) {
            var pt = m.GetParameters()[0].ParameterType;
            Type elem = pt.IsArray ? pt.GetElementType() : (pt.IsGenericType && pt.GetGenericArguments().Length == 1 ? pt.GetGenericArguments()[0] : null);
            if (elem == null) continue;
            object update = MakeUpdate(elem, it, v);
            if (update == null) continue;
            var arr = Array.CreateInstance(elem, 1);
            arr.SetValue(update, 0);
            object arg = pt.IsAssignableFrom(arr.GetType()) ? arr : Activator.CreateInstance(typeof(List<>).MakeGenericType(elem), new object[] { arr });
            if (!pt.IsInstanceOfType(arg)) continue;
            m.Invoke(s, new[] { arg });
            return;
        }
        throw new ToolError(AppNotResponding, $"server {type.Name} has no usable Write(IReadOnlyList<update>) method; the value was not written to the controller. Nothing was written.");
    }

    static object MakeUpdate(Type elem, ServerItem it, object v) {
        foreach (var c in elem.GetConstructors(BindingFlags.Public | BindingFlags.Instance)) {
            var ps = c.GetParameters();
            if (ps.Length != 2) continue;
            object first = ps[0].ParameterType.IsInstanceOfType(it) ? it : ps[0].ParameterType == typeof(string) ? it.ItemID : null;
            if (first == null || (v != null && !ps[1].ParameterType.IsInstanceOfType(v))) continue;
            return c.Invoke(new[] { first, v });
        }
        var d = elem.GetConstructor(Type.EmptyTypes);
        if (d != null) {
            var o = d.Invoke(null);
            var pItem = elem.GetProperty("Item") ?? elem.GetProperty("ServerItem");
            var pVal = elem.GetProperty("Value");
            if (pItem != null && pVal != null && pItem.PropertyType.IsInstanceOfType(it)) { pItem.SetValue(o, it); pVal.SetValue(o, v); return o; }
        }
        return null;
    }

    // ---- build census ----

    [McpServerTool, Description("Read-only census of a build group (e3d_build): JSON {group, exists, id, children:[{name,type,location}], foreign:[name], orphans:[name]}. children are the group's direct children with their WORLD location '(x,y,z)'. foreign lists children whose names do not start with '<group>__'. orphans lists visuals ANYWHERE in the document whose names start with '<group>__' but whose parent is not the group (a copy that landed at top level). exists=false (and empty lists apart from orphans) when no visual has that name. Use this when verifying or before replacing a built group. Do NOT use this to change the model.")]
    public McpResult<string> E3dbGroupCensus([Description("Group visual name.")] string group) =>
        RunCaught(McpPermission.AllowSceneRead, app => {
            if (string.IsNullOrWhiteSpace(group)) throw new ToolError(InvalidValue, "group must be a non-empty visual name.");
            var prefix = group + "__";
            var g = app.Document.Visuals.FirstOrDefault(x => string.Equals(x.Name, group, StringComparison.Ordinal)) ?? FindV(app, group);
            var children = new List<object>(); var foreign = new List<string>();
            if (g != null) {
                foreach (var c in g.Children) {
                    children.Add(new { name = c.Name, type = c.GetType().Name, location = Vec(c.WorldLocation) });
                    if (!c.Name.StartsWith(prefix, StringComparison.Ordinal)) foreign.Add(c.Name);
                }
            }
            var orphans = app.Document.Visuals
                .Where(x => x.Name != null && x.Name.StartsWith(prefix, StringComparison.Ordinal) && (g == null || !ReferenceEquals(x.Parent, g)))
                .Select(x => x.Name).ToList();
            return Ok(new { group, exists = g != null, id = g?.Id.ToString(), children, foreign, orphans });
        });

    // ---- observation ----

    [McpServerTool, Description("Snapshot of sensors and motors as JSON {time, sensors:[{name,blocked}], motors:[{name,on,forward}]}: every visual with IsBlocked (photo eyes) or IsMotorOn (conveyors).")]
    public McpResult<string> E3dbSnapshot() =>
        RunCaught(McpPermission.AllowSceneRead, app => {
            var sensors = new List<object>(); var motors = new List<object>();
            foreach (var v in app.Document.Visuals) {
                var t = v.GetType();
                var pb = t.GetProperty("BlockedTime") != null ? t.GetProperty("IsBlocked") : null; var pm = t.GetProperty("IsMotorOn");
                if (pb != null) sensors.Add(new { name = v.FullName, blocked = pb.GetValue(v) });
                if (pm != null) motors.Add(new { name = v.FullName, on = pm.GetValue(v), forward = t.GetProperty("IsMotorForwards")?.GetValue(v) });
            }
            return Ok(new { time = app.Document.Time, sensors, motors });
        });

    [McpServerTool, Description("Tail of %APPDATA%\\Emulate3D\\demo3dlog.txt (get_log is capped at 50 entries). Optional regex filter. Returns JSON {lines[], count, truncated}.")]
    public McpResult<string> E3dbLogTail(int lines = 100, string filter = null) =>
        RunCaught(McpPermission.AllowSceneRead, app => {
            var p = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData), "Emulate3D", "demo3dlog.txt");
            using var fs = new FileStream(p, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete);
            using var sr = new StreamReader(fs);
            var all = sr.ReadToEnd().Split('\n').Select(l => l.TrimEnd('\r'));
            if (!string.IsNullOrEmpty(filter)) {
                System.Text.RegularExpressions.Regex rx;
                try { rx = new System.Text.RegularExpressions.Regex(filter); }
                catch (ArgumentException e) { throw new ToolError(InvalidValue, $"filter is not a valid regex: {e.Message}"); }
                all = all.Where(l => rx.IsMatch(l));
            }
            var matched = all.ToList();
            int n = Math.Clamp(lines, 1, 2000);
            var tail = matched.TakeLast(n).ToList();
            return Ok(new { lines = tail, count = tail.Count, truncated = matched.Count > tail.Count });
        });

    /// <summary>Number of e3db_view_shot calls since the bridge loaded; every tenth runs a full collection.</summary>
    static int viewShotCalls;

    [McpServerTool, Description("Screenshot of what the 3D VIEW CAMERA sees, saved as a PNG file under Documents\\e3d-mcp\\shots. Width/height in pixels (default 1280x720). savePath (optional) is a .png path relative to Documents or absolute; it must resolve inside Documents\\e3d-mcp\\shots, else invalid_value and nothing is written. Without savePath a timestamped name is used. camera (optional) is a view name (as in the Views menu) applied first. Rendered through IRenderManager.TryGetSnapshot on the active rendering view. preSize (optional, 'WxH') is the view size to put back afterwards instead of the size read before the shot (a batch passes frame 1's pre_size); restore is 'full' (default) or 'size'. After the shot the view is restored on the tool thread: IsAutoResolution is set back, UpdateResolution(pre_size) is called explicitly and a render is requested; the render is pumped and Settings.Resolution is measured. If it equals pre_size that is all (toggles 0, toggle_ms null). Only if it does not, 'full' falls back to another UpdateResolution plus a window toggle (SW_SHOWNORMAL or SW_MAXIMIZE, pump, fixed 800 ms wait, the other state, pump, 800 ms, render) and measures again; the window is toggled only as a fallback. 'size' never toggles (use it per frame in a batch and finish with e3db_view_restore). Bad preSize or restore is invalid_value and nothing is changed. Returns JSON {path, width, height, bytes, renderer, view_restore, private_mb}; renderer is \"view-snapshot\"; view_restore is {ok, size, pre_size, shot_size, auto, window_client, toggles, toggle_ms, attempts, error}: size is Settings.Resolution read back, ok is true only when size equals pre_size, and ok false means the view may be the wrong size or stale (error names both sizes); window_client is the main window client rect, reported only; private_mb is the Emulate3D process private bytes in MB after the shot (every tenth call is measured after a full garbage collection).")]
    public Task<McpResult<string>> E3dbViewShot(
        int width = 1280,
        int height = 720,
        [Description("Optional PNG path under Documents\\e3d-mcp\\shots (relative to Documents, e.g. 'e3d-mcp\\shots\\x.png').")] string savePath = null,
        [Description("Optional camera view name to switch to first.")] string camera = null,
        [Description("Optional 'WxH': the view size to restore to (default: the size read before the shot).")] string preSize = null,
        [Description("full (default: restore the size; the main window is toggled only as a fallback if the size did not come back) or size (restore the size only, never toggles).")] string restore = "full") =>
        RunCaughtAsync(McpPermission.AllowSceneRead, async app => {
            // refuse before mutate: every argument is checked before the camera moves or the resolution changes
            var want = ParseSize(preSize, nameof(preSize));
            bool toggle = ParseRestoreMode(restore);
            var path = ResolveShotPath(savePath);
            int w = Math.Clamp(width, 64, 3840), h = Math.Clamp(height, 64, 2160);
            var st = new ShotState();
            try {
                OnUi(app, () => {
                    if (!string.IsNullOrEmpty(camera)) app.SetCamera(camera, false);
                    ViewSnapshotToPng(app, w, h, path, st);
                    return 0;
                });
            } catch (Exception e) {
                // the resolution was touched: put the size back (no toggle) before the error goes out, and say so if that failed too
                if (!st.Touched || st.V == null) throw;
                var back = await RestoreView(app, st.V, st.PreAuto, want ?? (st.PreRes as System.Drawing.Size?), st.ShotSize, false);
                if (back.Ok) throw;
                var te = e as ToolError;
                throw new ToolError(te?.Code ?? AppNotResponding, $"{e.GetBaseException().Message} The view was not put back either: {back.Error}");
            }
            var viewRestore = await RestoreView(app, st.V, st.PreAuto, want ?? (st.PreRes as System.Drawing.Size?), st.ShotSize, toggle);
            if (System.Threading.Interlocked.Increment(ref viewShotCalls) % 10 == 0) {
                GC.Collect();
                GC.WaitForPendingFinalizers();
                GC.Collect();
            }
            double privateMb;
            using (var proc = System.Diagnostics.Process.GetCurrentProcess()) {
                proc.Refresh();
                privateMb = Math.Round(proc.PrivateMemorySize64 / 1048576.0, 1);
            }
            return Ok(new { path, width = w, height = h, bytes = new FileInfo(path).Length, renderer = "view-snapshot", view_restore = viewRestore, private_mb = privateMb });
        });

    [McpServerTool, Description("Put the 3D view back to a size after a batch of shots (e3db_view_shot with restore='size'): IsAutoResolution is left as it is, UpdateResolution(preSize) is called explicitly and a render requested; the render is pumped and Settings.Resolution is read back. If it equals preSize that is all (toggles 0, toggle_ms null). Only if it does not, the window is toggled as a fallback: UpdateResolution again, then SW_SHOWNORMAL if zoomed else SW_MAXIMIZE, pump, fixed 800 ms wait, the other state, pump, 800 ms, render, and Settings.Resolution is read back again. preSize is 'WxH' (each side 16..8192, required), normally the pre_size that the first shot of the batch reported; a missing or bad one is invalid_value and nothing is changed. Returns JSON {view_restore} with view_restore {ok, size, pre_size, shot_size, auto, window_client, toggles, toggle_ms, attempts, error}; ok false (size still differs, error names both sizes) is reported, not thrown. Use this once after a series, camera path or replay. Do NOT use this to take pictures (use e3db_view_shot).")]
    public Task<McpResult<string>> E3dbViewRestore(
        [Description("The size to restore, 'WxH' (e.g. '1440x1440').")] string preSize = null) =>
        RunCaughtAsync(McpPermission.AllowSceneRead, async app => {
            var pre = ParseSize(preSize, nameof(preSize)) ?? throw new ToolError(InvalidValue, "preSize is required ('WxH', e.g. '1440x1440'). Nothing was changed.");
            var v = OnUi(app, () => ResolveView(app, "view_restore"));
            var viewRestore = await RestoreView(app, v, null, pre, null, true);
            return Ok(new { view_restore = viewRestore });
        });

    [McpServerTool, Description("Point the 3D view camera. Either focus a visual (focus='Line3'), or set position and target as '(x,y,z)' in metres (Y is up). Returns JSON {camera:{position,target}, redraw} after the move; redraw is \"requested\" or \"failed: <why>\" (a render is requested and the control invalidated so the view repaints while the model is stopped; model time never changes).")]
    public McpResult<string> E3dbView(string focus = null, string position = null, string target = null) =>
        RunCaught(McpPermission.AllowSceneRead, app => {
            Vector3? pos = null, tgt = null;
            if (!string.IsNullOrEmpty(position)) pos = ParseVec(position, nameof(position));
            if (!string.IsNullOrEmpty(target)) tgt = ParseVec(target, nameof(target));
            Visual fv = null;
            if (!string.IsNullOrEmpty(focus)) fv = FindV(app, focus) ?? throw new ToolError(UnknownArgument, $"visual '{focus}' not found.");
            if (fv != null) app.FocusWithoutSelect(fv, false);
            var c = app.Camera;
            if (pos.HasValue) c.Position = pos.Value;
            if (tgt.HasValue) c.Target = tgt.Value;
            var redraw = RequestRedraw(app);
            return Ok(new { camera = new { position = Vec(c.Position), target = Vec(c.Target) }, redraw });
        });

    // ---- scene setters ----
    // Each method resolves its target first (refuse-before-mutate), writes, and reads the value back. They use
    // RunCaught: the try/catch sits inside the OnUi delegate.

    [McpServerTool, Description("Set what a load creator (source) creates, from a snapshot: sets Props.Items[0].Factory of the creator to a new VisualFactoryFromVisual(snapshot) and reads it back. Assigning a factory stores a frozen copy (an XmlDocumentVisualFactory) and removes the visual it was built from, so snapshot must be a copy of template; this tool makes the snapshot a load itself (Props.IsLoad, PhysicsEnabled and Visible true, read back with the static PhysicsObject.IsLoad) and sets IsLoad on the new factory if it is false; template stays in the model. creator, template and snapshot are visual names. Refused with nothing written: creator not a load creator or with no items (invalid_value), a missing visual (unknown_argument), template that is itself a load (PhysicsObject.IsLoad true), a load in flight (invalid_value), snapshot that is not a PhysicsObject, or that still reads IsLoad false after it was set (invalid_value), snapshot equal to template or creator (invalid_value). Optional length, width and height (metres) size the load: the target is the given value, else the template's Length/Width/Height (TypeDescriptor), else its world bounds (reflection); a size that is unreadable and not given is invalid_value with nothing written. The size is written to the snapshot before the factory is built and read back. Optional conveyor (a visual name): a target width above its Width is invalid_value with nothing written. Returns JSON {creator, template, snapshot, items, before, factory, factory_type, from_visual, template_exists, snapshot_consumed, snapshot_is_load, factory_is_load, load_size}: load_size is {length, width, height, source} read back from the snapshot (source is given when any size was passed, else template); before and factory are the factory names before and after the write (reported, not compared); factory_type is the read-back type (XmlDocumentVisualFactory or VisualFactoryFromVisual); template_exists and snapshot_consumed say whether each visual is still in the model after the build. Use this when a source must create copies of a visual you built (e3d_scene load_type calls it). Do NOT use this to change other creator properties (use e3db_set_props).")]
    public McpResult<string> E3dbSetLoadFactory(
        [Description("Visual name of the load creator (source).")] string creator,
        [Description("Visual name of the template the creator should copy; it must not be a load in flight.")] string template,
        [Description("Visual name of the snapshot copy of the template with IsLoad true; the factory is built from it.")] string snapshot,
        [Description("Optional load length in metres. Omit to use the template's Length.")] double? length = null,
        [Description("Optional load width in metres. Omit to use the template's Width.")] double? width = null,
        [Description("Optional load height in metres. Omit to use the template's Height.")] double? height = null,
        [Description("Optional visual name of the conveyor the loads ride on: a target width above its Width is invalid_value.")] string conveyor = null) =>
        RunCaught(McpPermission.AllowSceneModification, app => {
            if (string.IsNullOrWhiteSpace(creator)) throw new ToolError(InvalidValue, "creator must be a visual name. Nothing was written.");
            if (string.IsNullOrWhiteSpace(template)) throw new ToolError(InvalidValue, "template must be a visual name. Nothing was written.");
            if (string.IsNullOrWhiteSpace(snapshot)) throw new ToolError(InvalidValue, "snapshot must be a visual name. Nothing was written.");
            var c = FindV(app, creator) ?? throw new ToolError(UnknownArgument, $"Visual '{creator}' not found. Use find_visual or enumerate_document to get the exact name. Nothing was written.");
            var t = FindV(app, template) ?? throw new ToolError(UnknownArgument, $"Visual '{template}' not found. Use find_visual or enumerate_document to get the exact name. Nothing was written.");
            var s = FindV(app, snapshot) ?? throw new ToolError(UnknownArgument, $"Visual '{snapshot}' not found. Use find_visual or enumerate_document to get the exact name. Nothing was written.");
            if (!(c.Props is BasicLoadCreatorProperties props)) throw new ToolError(InvalidValue, $"'{c.Name}' ({c.GetType().Name}) is not a load creator. Nothing was written.");
            if (props.Items == null || props.Items.Count == 0 || props.Items[0] == null) throw new ToolError(InvalidValue, $"'{c.Name}' has no Items to set a factory on. Nothing was written.");
            if (ReferenceEquals(c, t)) throw new ToolError(InvalidValue, "creator and template are the same visual. Nothing was written.");
            if (ReferenceEquals(s, t) || ReferenceEquals(s, c)) throw new ToolError(InvalidValue, "snapshot must be a separate copy of the template. Nothing was written.");
            if (VisualIsLoad(t)) throw new ToolError(InvalidValue, $"template '{t.Name}' is a load in flight (IsLoad is true); use the hidden template, not a running load. Nothing was written.");
            if (!(s is PhysicsObject sp)) throw new ToolError(InvalidValue, $"snapshot '{s.Name}' ({s.GetType().Name}) is not a PhysicsObject, so it cannot be a load. Nothing was written.");
            // Size: resolved and checked before anything is written, then written to the snapshot and read back.
            var target = ResolveLoadSize(t, length, width, height, out var sizeSource);
            if (!string.IsNullOrWhiteSpace(conveyor)) {
                var cv = FindV(app, conveyor) ?? throw new ToolError(UnknownArgument, $"Visual '{conveyor}' not found. Use find_visual or enumerate_document to get the exact name. Nothing was written.");
                var cw = ReadSizeProp(cv, "Width") ?? throw new ToolError(InvalidValue, $"conveyor '{cv.Name}' ({cv.GetType().Name}) has no readable Width to compare the load width with. Nothing was written.");
                if (target[1] > cw + 1e-6) throw new ToolError(InvalidValue, FormattableString.Invariant($"load width {target[1]:0.###} m is above the Width {cw:0.###} m of conveyor '{cv.Name}'. Nothing was written."));
            }
            var loadSize = WriteLoadSize(sp, target);
            // The snapshot is made a load here (not by the service): IsLoad, PhysicsEnabled and Visible, then read back.
            sp.Props.IsLoad = true;
            sp.Props.PhysicsEnabled = true;
            sp.Visible = true;
            if (!VisualIsLoad(s)) throw new ToolError(InvalidValue, $"snapshot '{s.Name}' ({s.GetType().Name}) still reads IsLoad false after IsLoad was set, so loads built from it would never move. Nothing was written.");
            var snapshotIsLoad = VisualIsLoad(s); // read before the factory consumes the snapshot
            var before = FactoryName(props.Items[0].Factory);
            var templateName = t.Name;
            var snapshotName = s.Name;
            props.Items[0].Factory = new VisualFactoryFromVisual(s);
            var f = props.Items[0].Factory;
            if (f != null && !f.IsLoad) f.IsLoad = true;
            var templateExists = FindV(app, templateName) != null;
            var snapshotConsumed = FindV(app, snapshotName) == null;
            return Ok(new { creator = c.Name, template = templateName, snapshot = snapshotName, items = props.Items.Count, before, factory = FactoryName(f), factory_type = f?.GetType().Name, from_visual = f is VisualFactoryFromVisual, template_exists = templateExists, snapshot_consumed = snapshotConsumed, snapshot_is_load = snapshotIsLoad, factory_is_load = f != null && f.IsLoad, load_size = new { length = loadSize[0], width = loadSize[1], height = loadSize[2], source = sizeSource } });
        });

    /// <summary>The value of a numeric size property (Length, Width or Height) through the TypeDescriptor, or null when it is missing or unreadable.</summary>
    static double? ReadSizeProp(object v, string name) {
        try {
            var pd = TypeDescriptor.GetProperties(v).Find(name, true);
            var raw = pd?.GetValue(v);
            if (raw == null) return null;
            var d = Convert.ToDouble(raw, Inv);
            return double.IsNaN(d) || double.IsInfinity(d) ? (double?)null : d;
        } catch (Exception) { return null; }
    }

    /// <summary>World bounds size {x, y, z} by reflection (WorldBounds, WorldBoundingBox, BoundingBox or Bounds with Min/Max or Size), or null.</summary>
    static double[] BoundsSize(Visual v) {
        foreach (var name in new[] { "WorldBounds", "WorldBoundingBox", "BoundingBox", "Bounds" }) {
            try {
                var b = v.GetType().GetProperty(name)?.GetValue(v);
                if (b == null) continue;
                var bt = b.GetType();
                var mn = bt.GetProperty("Min")?.GetValue(b); var mx = bt.GetProperty("Max")?.GetValue(b);
                if (mn is Vector3 a && mx is Vector3 z) return new[] { (double)(z.X - a.X), (double)(z.Y - a.Y), (double)(z.Z - a.Z) };
                if (bt.GetProperty("Size")?.GetValue(b) is Vector3 sz) return new[] { (double)sz.X, (double)sz.Y, (double)sz.Z };
            } catch (Exception) { }
        }
        return null;
    }

    /// <summary>The primitive kind of a visual (BoxVisual, CylinderVisual or SphereVisual, matched by type name up the base chain), or null for any other type.</summary>
    static string PrimitiveKind(object v) {
        for (var t = v.GetType(); t != null; t = t.BaseType)
            if (t.Name == "BoxVisual" || t.Name == "CylinderVisual" || t.Name == "SphereVisual") return t.Name;
        return null;
    }

    /// <summary>The one size map. Load axes: length = along travel (X), width = across the belt (Z), height (Y).
    /// BoxVisual: length = Width, width = Depth, height = Height. CylinderVisual (upright): length = width = 2 x Radius, height = Length.
    /// SphereVisual: all three = 2 x Radius. Any other type: its Length/Width/Height. Returns the property writes {property, value} that put
    /// {length, width, height} on the visual (null for a type that is only read), and throws invalid_value for a size the primitive cannot hold.
    /// Used by ReadVisualSize, WriteLoadSize and e3db_loads.</summary>
    static (string Prop, double Value)[] LoadSizeMap(Visual v, double[] size) {
        switch (PrimitiveKind(v)) {
            case "BoxVisual":
                return new[] { ("Width", size[0]), ("Depth", size[1]), ("Height", size[2]) };
            case "CylinderVisual":
                if (Math.Abs(size[0] - size[1]) > 1e-4) throw new ToolError(InvalidValue, FormattableString.Invariant($"a cylinder load is round: length {size[0]:0.####} m and width {size[1]:0.####} m must be equal (snapshot '{v.Name}'). Nothing was written."));
                return new[] { ("Radius", size[0] / 2), ("Length", size[2]) };
            case "SphereVisual":
                if (Math.Abs(size[0] - size[1]) > 1e-4 || Math.Abs(size[0] - size[2]) > 1e-4) throw new ToolError(InvalidValue, FormattableString.Invariant($"a sphere load is round: length {size[0]:0.####} m, width {size[1]:0.####} m and height {size[2]:0.####} m must be equal (snapshot '{v.Name}'). Nothing was written."));
                return new[] { ("Radius", size[0] / 2) };
        }
        var pds = TypeDescriptor.GetProperties(v);
        if (pds.Find("Length", true) == null && pds.Find("Width", true) == null && pds.Find("Height", true) == null) {
            var numeric = pds.Cast<PropertyDescriptor>().Where(p => IsNumericType(p.PropertyType)).Select(p => p.Name).OrderBy(n => n, StringComparer.Ordinal).ToList();
            throw new ToolError(InvalidValue, $"'{v.Name}' is a {v.GetType().Name}, which has no Length/Width/Height and is not a BoxVisual, CylinderVisual or SphereVisual, so the load cannot be sized. Its numeric properties: {(numeric.Count == 0 ? "(none)" : string.Join(", ", numeric))}. Nothing was written.");
        }
        return new[] { ("Length", size[0]), ("Width", size[1]), ("Height", size[2]) };
    }

    static bool IsNumericType(Type t) {
        t = Nullable.GetUnderlyingType(t) ?? t;
        return t == typeof(double) || t == typeof(float) || t == typeof(int) || t == typeof(long) || t == typeof(short) || t == typeof(decimal);
    }

    /// <summary>The size of a visual as {length, width, height} through the size map (Box, Cylinder, Sphere, else Length/Width/Height); the world bounds (X length, Z width, Y height) for what the map cannot read; null when neither is readable.</summary>
    static double[] ReadVisualSize(Visual v) {
        switch (PrimitiveKind(v)) {
            case "BoxVisual": {
                var w = ReadSizeProp(v, "Width"); var d = ReadSizeProp(v, "Depth"); var h = ReadSizeProp(v, "Height");
                if (w.HasValue && d.HasValue && h.HasValue) return new[] { w.Value, d.Value, h.Value };
                break;
            }
            case "CylinderVisual": {
                var r = ReadSizeProp(v, "Radius"); var len = ReadSizeProp(v, "Length");
                if (r.HasValue && len.HasValue) return new[] { 2 * r.Value, 2 * r.Value, len.Value };
                break;
            }
            case "SphereVisual": {
                var r = ReadSizeProp(v, "Radius");
                if (r.HasValue) return new[] { 2 * r.Value, 2 * r.Value, 2 * r.Value };
                break;
            }
            default: {
                var l = ReadSizeProp(v, "Length"); var w = ReadSizeProp(v, "Width"); var h = ReadSizeProp(v, "Height");
                if (l.HasValue && w.HasValue && h.HasValue) return new[] { l.Value, w.Value, h.Value };
                var bs0 = BoundsSize(v);
                if (bs0 == null) return null;
                return new[] { l ?? bs0[0], w ?? bs0[2], h ?? bs0[1] };
            }
        }
        var bs = BoundsSize(v);
        return bs == null ? null : new[] { bs[0], bs[2], bs[1] };
    }

    /// <summary>Target load size {length, width, height}: each given value, else the template's. Throws invalid_value (nothing written) for a bad given value or an unreadable template size that was not given.</summary>
    static double[] ResolveLoadSize(Visual template, double? length, double? width, double? height, out string source) {
        var given = new[] { length, width, height };
        var names = new[] { "length", "width", "height" };
        for (int i = 0; i < 3; i++)
            if (given[i].HasValue && (double.IsNaN(given[i].Value) || double.IsInfinity(given[i].Value) || given[i].Value <= 0))
                throw new ToolError(InvalidValue, FormattableString.Invariant($"{names[i]} must be a positive number of metres (got {given[i].Value}). Nothing was written."));
        source = given.Any(g => g.HasValue) ? "given" : "template";
        var have = given.Select(g => g).ToArray();
        double[] fromTemplate = null;
        if (have.Any(g => !g.HasValue)) {
            fromTemplate = ReadVisualSize(template);
            if (fromTemplate == null) throw new ToolError(InvalidValue, $"the size of template '{template.Name}' ({template.GetType().Name}) is unreadable (no Length/Width/Height and no world bounds); pass length, width and height. Nothing was written.");
        }
        var target = new double[3];
        for (int i = 0; i < 3; i++) target[i] = have[i] ?? fromTemplate[i];
        for (int i = 0; i < 3; i++)
            if (!(target[i] > 0)) throw new ToolError(InvalidValue, FormattableString.Invariant($"the {names[i]} of template '{template.Name}' reads {target[i]}, not a positive size; pass length, width and height. Nothing was written."));
        return target;
    }

    /// <summary>Write {length, width, height} to the snapshot through the size map (LoadSizeMap) and return the size read back through the same map. A missing or read-only property, a cylinder that is not round, a sphere that is not equal on all sides, an unsizable type, or a value that does not read back is invalid_value.</summary>
    static double[] WriteLoadSize(PhysicsObject snapshot, double[] size) {
        var writes = LoadSizeMap(snapshot, size);
        var pds = TypeDescriptor.GetProperties(snapshot);
        var props = new PropertyDescriptor[writes.Length];
        for (int i = 0; i < writes.Length; i++) {
            props[i] = pds.Find(writes[i].Prop, true);
            if (props[i] == null || props[i].IsReadOnly) throw new ToolError(InvalidValue, $"snapshot '{snapshot.Name}' ({snapshot.GetType().Name}) has no writable {writes[i].Prop}, so the load cannot be sized. Nothing was written.");
        }
        for (int i = 0; i < writes.Length; i++) props[i].SetValue(snapshot, Convert.ChangeType(writes[i].Value, props[i].PropertyType, Inv));
        for (int i = 0; i < writes.Length; i++) {
            var got = ReadSizeProp(snapshot, writes[i].Prop) ?? double.NaN;
            if (!(Math.Abs(got - writes[i].Value) <= 1e-4)) throw new ToolError(InvalidValue, FormattableString.Invariant($"snapshot '{snapshot.Name}' reads {writes[i].Prop} {got:0.####} after {writes[i].Value:0.####} was written. Nothing was written."));
        }
        var back = ReadVisualSize(snapshot) ?? throw new ToolError(InvalidValue, $"snapshot '{snapshot.Name}' ({snapshot.GetType().Name}) size is unreadable after it was written. Nothing was written.");
        for (int i = 0; i < 3; i++)
            if (!(Math.Abs(back[i] - size[i]) <= 1e-4)) throw new ToolError(InvalidValue, FormattableString.Invariant($"snapshot '{snapshot.Name}' reads size {back[0]:0.####} x {back[1]:0.####} x {back[2]:0.####} after {size[0]:0.####} x {size[1]:0.####} x {size[2]:0.####} was written. Nothing was written."));
        return back;
    }

    [McpServerTool, Description("Read-only list of the loads in the model: JSON [{name, location, size}] for every visual where PhysicsObject.IsLoad is true. location is '(x,y,z)' in world metres; size is {length, width, height} through the per-primitive size map (BoxVisual Width/Depth/Height, CylinderVisual 2 x Radius and Length, SphereVisual 2 x Radius, else Length/Width/Height, else the world bounds) or null when unreadable. Use this when you need to see which loads exist and where they are, for example to check that a source's loads move. Do NOT use this to read visual properties (use e3db_get_props).")]
    public McpResult<string> E3dbLoads() =>
        RunCaught(McpPermission.AllowSceneRead, app => {
            var loads = new List<object>();
            foreach (var v in app.Document.Visuals) {
                if (!VisualIsLoad(v)) continue;
                var sz = ReadVisualSize(v);
                loads.Add(new { name = v.Name, location = Vec(v.WorldLocation), size = sz == null ? null : new { length = sz[0], width = sz[1], height = sz[2] } });
            }
            return Ok(loads);
        });

    [McpServerTool, Description("Read or set the scene background and floor (Document.Scene.Props): topColor and bottomColor as '#RRGGBB', showFloor true or false. Every given value is parsed first and a bad one gives invalid_value with nothing written; arguments left out are not touched. With no arguments it only reads. Returns JSON {top_color, bottom_color, show_floor, written:[names]} read back from the scene after the write. Use this when the background colours or the default floor of the scene must change or be read. Do NOT use this to colour a visual (use e3db_set_props).")]
    public McpResult<string> E3dbScene(
        [Description("Top background colour '#RRGGBB'. Omit to leave it.")] string topColor = null,
        [Description("Bottom background colour '#RRGGBB'. Omit to leave it.")] string bottomColor = null,
        [Description("Show the default floor. Omit to leave it.")] bool? showFloor = null) =>
        RunCaught(McpPermission.AllowSceneModification, app => {
            var top = topColor == null ? (System.Drawing.Color?)null : ParseHexColor(topColor, "topColor");
            var bottom = bottomColor == null ? (System.Drawing.Color?)null : ParseHexColor(bottomColor, "bottomColor");
            var props = app.Document.Scene?.Props ?? throw new ToolError(AppNotResponding, "The document has no Scene properties. Nothing was written.");
            var written = new List<string>();
            if (top.HasValue) { props.TopColor = top.Value; written.Add("top_color"); }
            if (bottom.HasValue) { props.BottomColor = bottom.Value; written.Add("bottom_color"); }
            if (showFloor.HasValue) { props.ShowFloor = showFloor.Value; written.Add("show_floor"); }
            return Ok(new { top_color = HexColor(props.TopColor), bottom_color = HexColor(props.BottomColor), show_floor = props.ShowFloor, written });
        });

    [McpServerTool, Description("Put an image on a visual's material: loads imagePath (an absolute .png/.jpg/.jpeg/.bmp file) with D3DTexture.FromImage, adds it ONCE to Document.Resources.Textures (a texture with the same name is reused, never added twice) and sets the visual's Material.Texture to it. The visual must have a Material property, else invalid_value; a missing file or an unreadable image is invalid_value; on any refusal nothing is written. Returns JSON {visual, texture, added, textures, applied, width, height}: added is false when the texture already existed, textures is the library size, applied is the texture name read back from the material. Use this when a visual needs a picture or logo on its surface. Do NOT use this to set a plain colour (use e3db_set_props).")]
    public McpResult<string> E3dbApplyTexture(
        [Description("Visual name or path, e.g. Panel1.")] string visual,
        [Description("Absolute path of the image file on the Emulate3D machine.")] string imagePath) =>
        RunCaught(McpPermission.AllowSceneModification, app => {
            var v = FindV(app, visual) ?? throw new ToolError(UnknownArgument, $"Visual '{visual}' not found. Use find_visual or enumerate_document to get the exact name. Nothing was written.");
            var matProp = TypeDescriptor.GetProperties(v).Find("Material", true);
            if (!(matProp?.GetValue(v) is MeshMaterialProperty mat)) throw new ToolError(InvalidValue, $"'{v.Name}' ({v.GetType().Name}) has no Material property to put a texture on. Nothing was written.");
            if (string.IsNullOrWhiteSpace(imagePath) || !Path.IsPathRooted(imagePath)) throw new ToolError(InvalidValue, "imagePath must be an absolute path. Nothing was written.");
            var ext = Path.GetExtension(imagePath).ToLowerInvariant();
            if (ext != ".png" && ext != ".jpg" && ext != ".jpeg" && ext != ".bmp") throw new ToolError(InvalidValue, "imagePath must be a .png, .jpg, .jpeg or .bmp file. Nothing was written.");
            if (!File.Exists(imagePath)) throw new ToolError(InvalidValue, $"{imagePath} does not exist. Nothing was written.");
            var lib = app.Document.Resources.Textures;
            var name = Path.GetFileNameWithoutExtension(imagePath);
            var existing = lib.Textures.Where(kv => string.Equals(kv.Value, name, StringComparison.Ordinal)).Select(kv => kv.Key).FirstOrDefault();
            bool added = existing == null || existing.IsNull;
            TextureReference reference = existing;
            int width = 0, height = 0;
            if (added) {
                D3DTexture tex;
                try {
                    var bytes = File.ReadAllBytes(imagePath);
                    // The stream stays open: the image reads from it lazily.
                    var image = System.Drawing.Image.FromStream(new MemoryStream(bytes));
                    tex = D3DTexture.FromImage(image, bytes);
                } catch (Exception e) { throw new ToolError(InvalidValue, $"{imagePath} is not a readable image ({e.GetBaseException().Message}). Nothing was written."); }
                tex.Name = name;
                width = tex.Width; height = tex.Height;
                reference = lib[tex];
                if (reference == null || reference.IsNull || !lib.Textures.ContainsKey(reference)) throw new ToolError(AppNotResponding, $"The texture '{name}' did not land in Document.Resources.Textures.");
            } else if (lib[reference] is ITexture known) { width = known.Width; height = known.Height; }
            mat.Texture = reference;
            var applied = lib.GetTextureName(mat.Texture);
            return Ok(new { visual = v.Name, texture = name, added, textures = lib.Count, applied, width, height });
        });

    // ---- recording ----
    // Start and stop run on the UI thread through RunCaught. The bridge keeps the one recording in flight in
    // static fields (a second start is refused) so stop and status can answer without asking the app.

    static readonly object recordLock = new object();
    static bool recordActive;
    static string recordName, recordPath;
    static double recordStartT;

    [McpServerTool, Description("Start recording the simulation with App.StartVideoRecording into Documents\\e3d-mcp\\recordings\\<name>.raw3d (UI thread). name is a bare file name (letters, digits, '.', '_', '-', max 64; an optional .raw3d suffix is accepted): a path separator, drive colon, '..' or any other character is invalid_value. An existing file is never overwritten (invalid_value), and a second start while one recording is active is invalid_value; on any refusal nothing is started. Returns JSON {name, path, recording, model_t}. Use this when a run must be kept as a raw3d recording (for example for a USD export). Do NOT use this to take pictures (use e3db_view_shot).")]
    public McpResult<string> E3dbRecordStart([Description("Bare recording name, e.g. 'take-1'.")] string name) =>
        RunCaught(McpPermission.AllowSceneRead, app => {
            var path = ResolveRecordingPath(name);
            lock (recordLock) {
                if (recordActive) throw new ToolError(InvalidValue, $"A recording is already running ('{recordName}'). Stop it first. Nothing was started.");
                app.StartVideoRecording(path);
                recordActive = true;
                recordName = Path.GetFileNameWithoutExtension(path);
                recordPath = path;
                recordStartT = app.Document.Time;
            }
            return Ok(new { name = recordName, path, recording = true, model_t = recordStartT });
        });

    [McpServerTool, Description("Stop the recording started by e3db_record_start (App.StopVideoRecording on the UI thread) and read the file back. Returns JSON {name, path, bytes, is_zip, entries, model_t_start, model_t_end}: bytes is the file length after the stop, is_zip says the file opens as a zip archive (a raw3d is one) and entries is its entry count (0 when not a zip). No recording running is invalid_value. Use this to finish a recording and check the file. Do NOT use this to read progress (use e3db_record_status).")]
    public McpResult<string> E3dbRecordStop() =>
        RunCaught(McpPermission.AllowSceneRead, app => {
            string name, path;
            double t0;
            lock (recordLock) {
                if (!recordActive) throw new ToolError(InvalidValue, "No recording is running. Nothing was stopped.");
                name = recordName; path = recordPath; t0 = recordStartT;
                recordActive = false; recordName = null; recordPath = null;
            }
            app.StopVideoRecording();
            var t1 = app.Document.Time;
            long bytes = 0;
            // The file can lag the stop call; give it a moment to appear and grow.
            for (int i = 0; i < 20; i++) {
                bytes = File.Exists(path) ? new FileInfo(path).Length : 0;
                if (bytes > 0) break;
                System.Threading.Thread.Sleep(100);
            }
            bool isZip = false;
            int entries = 0;
            if (bytes > 0) {
                try {
                    using var zip = System.IO.Compression.ZipFile.OpenRead(path);
                    entries = zip.Entries.Count;
                    isZip = true;
                } catch (Exception) { isZip = false; entries = 0; }
            }
            return Ok(new { name, path, bytes, is_zip = isZip, entries, model_t_start = t0, model_t_end = t1 });
        });

    [McpServerTool, Description("Read-only recording state: JSON {recording, name, path, model_t_start, model_t, bytes}. name, path and model_t_start are null when no recording is running; bytes is the current file length (0 when none). Use this to see whether a recording is running. Do NOT use this to stop it (use e3db_record_stop).")]
    public McpResult<string> E3dbRecordStatus() =>
        RunCaught(McpPermission.AllowSceneRead, app => {
            lock (recordLock) {
                long bytes = recordActive && recordPath != null && File.Exists(recordPath) ? new FileInfo(recordPath).Length : 0;
                return Ok(new { recording = recordActive, name = recordName, path = recordPath, model_t_start = recordActive ? (double?)recordStartT : null, model_t = app.Document.Time, bytes });
            }
        });

    // ---- Omniverse connector and USD export ----
    // All three run on the UI thread through RunCaught. The connector type lives in the Emulate3D.NvidiaOmniverse
    // package, which is not a reference of this bridge, so it is found and called by reflection.

    const string ConnectorTypeName = "Demo3D.Components.NvidiaOmniverse, Emulate3D.NvidiaOmniverse";
    const string ConnectorPackage = "Emulate3D.NvidiaOmniverse";
    const string CapabilityMissing = "capability_missing";

    /// <summary>The connector type if it resolves, else null. Falls back to a scan of the loaded assemblies.</summary>
    static Type FindConnectorType() {
        try {
            var t = Type.GetType(ConnectorTypeName, false);
            if (t != null) return t;
        } catch (Exception) { /* fall through to the scan */ }
        try {
            foreach (var a in AppDomain.CurrentDomain.GetAssemblies()) {
                if (!string.Equals(a.GetName().Name, ConnectorPackage, StringComparison.OrdinalIgnoreCase)) continue;
                var t = a.GetType("Demo3D.Components.NvidiaOmniverse", false);
                if (t != null) return t;
            }
        } catch (Exception) { /* not loaded */ }
        return null;
    }

    [McpServerTool, Description("Report the Omniverse connector (UI thread): JSON {installed, type, version, assembly}. installed is true when the type Demo3D.Components.NvidiaOmniverse, Emulate3D.NvidiaOmniverse resolves; version is that assembly's version (null when it does not resolve). Reads only. Use this to check the connector before an export or an install. Do NOT use this to install it (use e3db_connector_install).")]
    public McpResult<string> E3dbConnector() =>
        RunCaught(McpPermission.AllowSceneRead, app => {
            var t = FindConnectorType();
            return Ok(new {
                installed = t != null,
                type = t?.FullName,
                version = t?.Assembly.GetName().Version?.ToString(),
                assembly = t?.Assembly.GetName().Name,
            });
        });

    [McpServerTool, Description("Install the Omniverse connector package Emulate3D.NvidiaOmniverse (UI thread, idempotent). When the connector type already resolves it returns {status:'already_installed', version} and makes no package call. Otherwise it asks App.GetPackageManager(null).CanInstall, then calls Install on the last of App.PackageFeed.AllVersionsFor('Emulate3D.NvidiaOmniverse') and returns {status:'install_started', version, task} without waiting for it (poll e3db_connector). When the feed needs the store sign-in, or CanInstall is false, or the feed lists no version, it returns capability_missing and installs nothing; it never types a login. Use this only after the operator confirmed an install. Do NOT use this to check state (use e3db_connector).")]
    public McpResult<string> E3dbConnectorInstall() =>
        RunCaught(McpPermission.AllowSceneModification, app => {
            var t = FindConnectorType();
            if (t != null) return Ok(new { status = "already_installed", version = t.Assembly.GetName().Version?.ToString() });
            var feed = app.PackageFeed;
            if (feed is Demo3D.PackageManager.CustomWebPackageFeed web && (!web.Authorised || web.AuthorisationFailed))
                throw new ToolError(CapabilityMissing, "The package feed needs the store sign-in before it lists packages. Sign in in the Emulate3D package manager, then retry. Nothing was installed.");
            var last = feed.AllVersionsFor(ConnectorPackage)?.LastOrDefault();
            if (last == null) throw new ToolError(CapabilityMissing, $"The package feed lists no version of {ConnectorPackage} (offline, or sign-in needed). Nothing was installed.");
            // The version type (Semver) is not among the reference assemblies, so it is only read through reflection.
            var version = last.GetType().GetProperty("Version")?.GetValue(last)?.ToString();
            var pm = app.GetPackageManager(null);
            if (!pm.CanInstall(last)) throw new ToolError(CapabilityMissing, $"The package manager cannot install {ConnectorPackage} {version} (sign-in, licence or edition). Nothing was installed.");
            var install = typeof(Demo3D.PackageManager.IPackageManager).GetMethods().First(m => m.Name == "Install" && m.GetParameters().Length == 1 && m.GetParameters()[0].ParameterType.IsInstanceOfType(last));
            var task = install.Invoke(pm, new object[] { last }) as Task;
            return Ok(new { status = "install_started", version, task = task?.Status.ToString() });
        });

    [McpServerTool, Description("Export a raw3d recording to USD with the Omniverse connector (UI thread; the GUI is busy for the whole export, about a minute per 44 s of recording): Activator.CreateInstance(type, App).ExportRaw(raw, usd, false). raw is an existing .raw3d and usd a new .usd, both inside Documents\\e3d-mcp\\recordings (forward slashes are turned into backslashes; a path outside, '..', a wrong extension, a missing raw or an existing usd is invalid_value and nothing is written). When the connector type does not resolve it returns capability_missing. After the export the tN.* texture entries of the raw3d are unzipped into Materials\\ beside the usd. Returns JSON {raw, usd, usd_bytes, textures, materials, wall_ms}. Use this to turn a recording into USD. Do NOT use this to record (use e3db_record_start).")]
    public McpResult<string> E3dbExportUsd([Description("Path of the .raw3d inside the recordings folder.")] string raw, [Description("Path of the .usd to create, inside the recordings folder.")] string usd) =>
        RunCaught(McpPermission.AllowSceneModification, app => {
            var rawPath = ResolveRecordingFile(raw, ".raw3d", "raw", mustExist: true);
            var usdPath = ResolveRecordingFile(usd, ".usd", "usd", mustExist: false);
            var type = FindConnectorType();
            if (type == null) throw new ToolError(CapabilityMissing, "The Omniverse connector (Demo3D.Components.NvidiaOmniverse, Emulate3D.NvidiaOmniverse) is not installed. Run e3d_record connector_install first. Nothing was written.");
            var export = type.GetMethod("ExportRaw", new[] { typeof(string), typeof(string), typeof(bool) }) ?? type.GetMethod("ExportRaw");
            if (export == null) throw new ToolError(CapabilityMissing, "The connector has no ExportRaw method. Nothing was written.");
            var started = DateTime.UtcNow;
            var exporter = Activator.CreateInstance(type, app);
            export.Invoke(exporter, new object[] { rawPath, usdPath, false });
            var wallMs = (long)(DateTime.UtcNow - started).TotalMilliseconds;
            var materials = Path.Combine(Path.GetDirectoryName(usdPath), "Materials");
            int textures = UnpackTextures(rawPath, materials);
            long usdBytes = File.Exists(usdPath) ? new FileInfo(usdPath).Length : 0;
            return Ok(new { raw = rawPath, usd = usdPath, usd_bytes = usdBytes, textures, materials, wall_ms = wallMs });
        });

    // ---- lifecycle ----

    [McpServerTool, Description("Restart the Emulate3D web server after a short delay so newly compiled custom tools register. The current MCP session drops; reconnect after ~5 s. Returns JSON {restart_in_ms}.")]
    public McpResult<string> E3dbRestartMcp([Description("Delay before restart in ms (default 1500).")] int delayMs = 1500) =>
        ExecuteMcpCommand(McpPermission.AllowCustomTools, app => {
            try {
                int delay = Math.Clamp(delayMs, 200, 30000);
                ScheduleServerRestart(app, delay);
                return Ok(new { restart_in_ms = delay });
            } catch (Exception e) { return ToFailure(e); }
        });

    // ---- helpers ----

    /// <summary>Public instance property or field-less lookup on the object's type, then on its interfaces (explicit implementations are not public on the class).</summary>
    static PropertyInfo FindShotProp(object o, string name) {
        var t = o.GetType();
        return t.GetProperty(name) ?? t.GetInterfaces().Select(i => i.GetProperty(name)).FirstOrDefault(p => p != null);
    }

    /// <summary>Public instance method with exactly argc parameters, on the object's type then its interfaces.</summary>
    static MethodInfo FindShotMethod(object o, string name, int argc) {
        var t = o.GetType();
        return t.GetMethods().Concat(t.GetInterfaces().SelectMany(i => i.GetMethods()))
            .FirstOrDefault(m => m.Name == name && m.GetParameters().Length == argc);
    }

    /// <summary>Reflective property read that names the failing step instead of throwing a bare NullReference.</summary>
    static object ShotGet(object o, string name, string step, string tool = "view_shot") {
        if (o == null) throw new ToolError(AppNotResponding, $"{tool} step '{step}' failed: {name} owner is null.");
        var p = FindShotProp(o, name) ?? throw new ToolError(AppNotResponding, $"{tool} step '{step}' failed: {o.GetType().Name} has no {name} property.");
        return p.GetValue(o);
    }

    /// <summary>The reflective handles on the active 3D view that the shot and the restore both use, resolved once per call.</summary>
    sealed class ViewObjs {
        public object View, Renderer, Rm, Settings;
        public PropertyInfo Auto, Res;
        public MethodInfo Update, Request, TrySnap;
    }

    /// <summary>What the shot keeps for the restore: the pre-shot resolution and auto flag (pre_size, auto), the shot size, and
    /// whether the resolution was touched at all. Filled in by <see cref="ViewSnapshotToPng"/> on the UI thread.</summary>
    sealed class ShotState {
        public ViewObjs V;
        public object PreRes, PreAuto;
        public System.Drawing.Size ShotSize;
        public bool Touched;
    }

    /// <summary>The view_restore reply: {ok, size, pre_size, shot_size, auto, window_client, toggles, toggle_ms, attempts, error}.
    /// toggles is 0 and toggle_ms null unless the fallback window toggle ran; toggle_ms is then the wall ms from the start of step a to the end of step b.</summary>
    sealed class ViewRestoreReply {
        [JsonPropertyName("ok")] public bool Ok { get; set; }
        [JsonPropertyName("size")] public string Size { get; set; }
        [JsonPropertyName("pre_size")] public string PreSize { get; set; }
        [JsonPropertyName("shot_size")] public string ShotSize { get; set; }
        [JsonPropertyName("auto")] public bool? Auto { get; set; }
        [JsonPropertyName("window_client")] public string WindowClient { get; set; }
        [JsonPropertyName("toggles")] public int Toggles { get; set; }
        [JsonPropertyName("toggle_ms")] public long? ToggleMs { get; set; }
        [JsonPropertyName("attempts")] public int Attempts { get; set; }
        [JsonPropertyName("error")] public string Error { get; set; }
    }

    /// <summary>Find the active rendering view and everything the shot and the restore call on it. Any gap is app_not_responding naming the step.</summary>
    static ViewObjs ResolveView(IBuilder app, string tool) {
        string step = "display";
        var display = ShotGet(app, "Display", step, tool);
        step = "view";
        var view = ShotGet(display, "RenderingView", step, tool);
        if (view == null) view = (ShotGet(display, "RenderingViews", step, tool) as System.Collections.IEnumerable)?.Cast<object>().FirstOrDefault();
        if (view == null) throw new ToolError(AppNotResponding, $"{tool} step 'view' failed: no rendering view (Display.RenderingView is null and RenderingViews is empty).");
        step = "renderer";
        var renderer = ShotGet(view, "Renderer", step, tool) ?? throw new ToolError(AppNotResponding, $"{tool} step 'renderer' failed: the rendering view has no Renderer.");
        step = "render_manager";
        var rm = ShotGet(app, "RenderManager", step, tool) ?? throw new ToolError(AppNotResponding, $"{tool} step 'render_manager' failed: app.RenderManager is null.");
        step = "settings";
        var settings = ShotGet(renderer, "Settings", step, tool) ?? throw new ToolError(AppNotResponding, $"{tool} step 'settings' failed: the renderer has no Settings.");
        return new ViewObjs {
            View = view, Renderer = renderer, Rm = rm, Settings = settings,
            Auto = FindShotProp(settings, "IsAutoResolution") ?? throw new ToolError(AppNotResponding, $"{tool} step 'settings' failed: Settings has no IsAutoResolution."),
            Res = FindShotProp(settings, "Resolution") ?? throw new ToolError(AppNotResponding, $"{tool} step 'settings' failed: Settings has no Resolution."),
            Update = FindShotMethod(renderer, "UpdateResolution", 1) ?? throw new ToolError(AppNotResponding, $"{tool} step 'update_resolution' failed: renderer has no UpdateResolution(Size)."),
            Request = FindShotMethod(rm, "RequestRender", 3) ?? throw new ToolError(AppNotResponding, $"{tool} step 'request_render' failed: RenderManager has no RequestRender(renderer, bool, bool)."),
            TrySnap = FindShotMethod(rm, "TryGetSnapshot", 4),
        };
    }

    /// <summary>Render the active 3D view with IRenderManager.TryGetSnapshot (the colour-data and thumbnail paths are NotImplemented or leak
    /// in 19.2.1, so neither is used) and save a w x h PNG. Everything is reflection. Runs on the UI thread. The pre-shot resolution and
    /// auto-resolution flag (pre_size, auto) are kept in <paramref name="st"/>; this method does NOT put them back: the tool thread runs
    /// RestoreView afterwards (also when this throws, st.Touched says whether the size was changed). Any failure is app_not_responding naming the step.</summary>
    static void ViewSnapshotToPng(IBuilder app, int w, int h, string path, ShotState st) {
        string step = "display";
        System.Drawing.Bitmap snap = null, shot = null;
        try {
            var v = st.V = ResolveView(app, "view_shot");
            var trySnap = v.TrySnap ?? throw new ToolError(AppNotResponding, "view_shot step 'try_get_snapshot' failed: RenderManager has no TryGetSnapshot.");
            st.PreAuto = v.Auto.GetValue(v.Settings);
            st.PreRes = v.Res.GetValue(v.Settings);

            int side = Math.Clamp(Math.Max(w, h) * 9 / 8, 256, 2048);
            step = "update_resolution";
            st.Touched = true;
            st.ShotSize = new System.Drawing.Size(side, side);
            v.Update.Invoke(v.Renderer, new object[] { st.ShotSize });
            step = "request_render";
            v.Request.Invoke(v.Rm, new object[] { v.Renderer, true, true });
            step = "try_get_snapshot";
            var args = new object[] { v.Renderer, true, false, null };
            bool got = (bool)trySnap.Invoke(v.Rm, args);
            snap = args[3] as System.Drawing.Bitmap;
            if (!got || snap == null) throw new ToolError(AppNotResponding, "view_shot step 'try_get_snapshot' failed: TryGetSnapshot returned no bitmap.");

            step = "crop_scale";
            // centre crop to w:h, then scale to w x h
            int cw = snap.Width, ch = snap.Height;
            if ((long)cw * h > (long)ch * w) cw = (int)((long)ch * w / h); else ch = (int)((long)cw * h / w);
            var src = new System.Drawing.Rectangle((snap.Width - cw) / 2, (snap.Height - ch) / 2, Math.Max(cw, 1), Math.Max(ch, 1));
            shot = new System.Drawing.Bitmap(w, h);
            using (var g = System.Drawing.Graphics.FromImage(shot)) {
                g.InterpolationMode = System.Drawing.Drawing2D.InterpolationMode.HighQualityBicubic;
                g.PixelOffsetMode = System.Drawing.Drawing2D.PixelOffsetMode.HighQuality;
                g.DrawImage(snap, new System.Drawing.Rectangle(0, 0, w, h), src, System.Drawing.GraphicsUnit.Pixel);
            }
            step = "save";
            shot.Save(path, ImageFormat.Png);
        } catch (ToolError) {
            throw;
        } catch (Exception e) {
            throw new ToolError(AppNotResponding, $"view_shot step '{step}' failed: {e.GetType().Name}: {e.GetBaseException().Message}");
        } finally {
            shot?.Dispose();
            snap?.Dispose();
        }
    }

    static class Win32View {
        [System.Runtime.InteropServices.StructLayout(System.Runtime.InteropServices.LayoutKind.Sequential)]
        public struct Rect { public int Left, Top, Right, Bottom; }
        [System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool GetClientRect(IntPtr hWnd, out Rect rect);
        [System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int cmd);
        [System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool IsZoomed(IntPtr hWnd);
        public const int SW_SHOWNORMAL = 1, SW_MAXIMIZE = 3;
    }

    /// <summary>"WxH" (digits, 16..8192 each, optional spaces, x or X) to a Size; null or empty gives null; anything else is invalid_value.</summary>
    static System.Drawing.Size? ParseSize(string text, string arg) {
        if (string.IsNullOrWhiteSpace(text)) return null;
        var m = System.Text.RegularExpressions.Regex.Match(text, @"^\s*(\d{1,5})\s*[xX]\s*(\d{1,5})\s*$");
        int w = m.Success ? int.Parse(m.Groups[1].Value, Inv) : 0, h = m.Success ? int.Parse(m.Groups[2].Value, Inv) : 0;
        if (!m.Success || w < 16 || w > 8192 || h < 16 || h > 8192)
            throw new ToolError(InvalidValue, $"{arg} must be 'WxH' with each side 16..8192 (e.g. '1440x1440'), got '{text}'. Nothing was changed.");
        return new System.Drawing.Size(w, h);
    }

    /// <summary>The restore argument of e3db_view_shot: "full" (default, also null or empty) is true, "size" is false; anything else is invalid_value.</summary>
    static bool ParseRestoreMode(string restore) {
        if (string.IsNullOrWhiteSpace(restore) || string.Equals(restore.Trim(), "full", StringComparison.OrdinalIgnoreCase)) return true;
        if (string.Equals(restore.Trim(), "size", StringComparison.OrdinalIgnoreCase)) return false;
        throw new ToolError(InvalidValue, $"restore must be 'full' or 'size', got '{restore}'. Nothing was changed.");
    }

    static IntPtr MainWindow() {
        using var proc = System.Diagnostics.Process.GetCurrentProcess();
        proc.Refresh();
        var hwnd = proc.MainWindowHandle;
        if (hwnd == IntPtr.Zero) throw new InvalidOperationException("the process has no main window to toggle");
        return hwnd;
    }

    /// <summary>The main window client rect as "WxH" (GetClientRect), or null when there is no main window. Reported only: the window
    /// holds menus and panels as well as the view, so it is not the measure.</summary>
    static string WindowClientText() {
        using var proc = System.Diagnostics.Process.GetCurrentProcess();
        proc.Refresh();
        var hwnd = proc.MainWindowHandle;
        return hwnd != IntPtr.Zero && Win32View.GetClientRect(hwnd, out var r) ? $"{r.Right - r.Left}x{r.Bottom - r.Top}" : null;
    }

    /// <summary>Put the pre-shot size back and measure. Runs on the tool thread as separate OnUi steps (the sleeps must not block the UI
    /// thread). Attempt 1 (no window toggle): IsAutoResolution back (when known), UpdateResolution(pre_size) explicitly, RequestRender, pump,
    /// then measure Settings.Resolution (window_client is reported too). Equal to pre_size: done, toggles 0, toggle_ms null. Otherwise, for
    /// full only (size mode never toggles), the fallback is attempt 2: UpdateResolution(pre_size) again, RequestRender, and the window toggle
    /// with fixed 800 ms waits (ShowWindow SW_SHOWNORMAL when zoomed else SW_MAXIMIZE, pump, wait, the other state, pump, wait, render), then
    /// measure again. Still not equal to pre_size: ok false, error names both sizes. Never throws: a failed step is ok false with error
    /// naming the step.</summary>
    static async Task<ViewRestoreReply> RestoreView(IBuilder app, ViewObjs v, object preAuto, System.Drawing.Size? pre, System.Drawing.Size? shotSize, bool toggle) {
        var reply = new ViewRestoreReply { PreSize = pre.HasValue ? SizeText(pre.Value) : null, ShotSize = shotSize.HasValue ? SizeText(shotSize.Value) : null };
        string step = "pre_size";
        try {
            if (!pre.HasValue) throw new InvalidOperationException("pre_size is unknown (the pre-shot resolution was not readable as a Size and none was given)");
            var target = pre.Value;
            int maxAttempts = toggle ? 2 : 1;
            object res = null;
            while (reply.Attempts < maxAttempts) {
                reply.Attempts++;
                step = "restore_size";
                bool first = reply.Attempts == 1;
                OnUi(app, () => {
                    if (first && preAuto != null) v.Auto.SetValue(v.Settings, preAuto);
                    v.Update.Invoke(v.Renderer, new object[] { target });
                    v.Request.Invoke(v.Rm, new object[] { v.Renderer, true, true });
                    if (first) PumpUi("window_client");
                    return 0;
                });
                if (!first) {
                    // the fallback: the explicit UpdateResolution did not stick, so make the view resize itself with the window toggle
                    step = "window_toggle";
                    reply.ToggleMs = (reply.ToggleMs ?? 0) + await ToggleMainWindow(app, v);
                    reply.Toggles++;
                }
                step = "measure";
                (res, reply.Auto, reply.WindowClient) = OnUi(app, () => (v.Res.GetValue(v.Settings), v.Auto.GetValue(v.Settings) as bool?, WindowClientText()));
                reply.Size = SizeText(res);
                if (res is System.Drawing.Size got && got == target) break;
            }
            reply.Ok = res is System.Drawing.Size done && done == target;
            if (!reply.Ok)
                reply.Error = $"view_restore: Settings.Resolution {reply.Size ?? "unreadable"} differs from pre_size {SizeText(target)} after {reply.Attempts} attempt(s)"
                    + (toggle ? $" and {reply.Toggles} window toggle(s)" : " (restore=size does not toggle the window)") + $" (window_client {reply.WindowClient ?? "unknown"}).";
        } catch (Exception e) {
            reply.Ok = false;
            reply.Error = $"view_restore step '{step}' failed: {e.GetType().Name}: {e.GetBaseException().Message}";
        }
        return reply;
    }

    static string SizeText(object o) => o is System.Drawing.Size s ? $"{s.Width}x{s.Height}" : o?.ToString();

    /// <summary>The fallback when UpdateResolution alone did not put the size back: ShowWindow on the process main window, step a is
    /// SW_SHOWNORMAL when zoomed, else SW_MAXIMIZE; step b the other state. Each step runs on the UI thread and pumps it; the fixed 800 ms
    /// waits run on a pool thread, never on the UI thread; RequestRender closes it so the view repaints at the new size. Returns the wall ms.</summary>
    static async Task<long> ToggleMainWindow(IBuilder app, ViewObjs v) {
        bool zoomed = OnUi(app, () => Win32View.IsZoomed(MainWindow()));
        var clock = System.Diagnostics.Stopwatch.StartNew();
        OnUi(app, () => { Win32View.ShowWindow(MainWindow(), zoomed ? Win32View.SW_SHOWNORMAL : Win32View.SW_MAXIMIZE); PumpUi("window_client"); return 0; });
        await Task.Run(() => System.Threading.Thread.Sleep(800));
        OnUi(app, () => { Win32View.ShowWindow(MainWindow(), zoomed ? Win32View.SW_MAXIMIZE : Win32View.SW_SHOWNORMAL); PumpUi("window_client"); return 0; });
        await Task.Run(() => System.Threading.Thread.Sleep(800));
        long ms = clock.ElapsedMilliseconds;
        OnUi(app, () => { v.Request.Invoke(v.Rm, new object[] { v.Renderer, true, true }); return 0; });
        return ms;
    }

    /// <summary>Let the UI process the resize: WPF Dispatcher.Invoke(Background, no-op) for a wpf (or window_client) viewport, WinForms
    /// Application.DoEvents for a control (or window_client) viewport. Reflection, so neither assembly is a hard reference.</summary>
    static void PumpUi(string source) {
        if (source != "control") {
            var dispT = Type.GetType("System.Windows.Threading.Dispatcher, WindowsBase");
            var prioT = Type.GetType("System.Windows.Threading.DispatcherPriority, WindowsBase");
            var disp = dispT?.GetProperty("CurrentDispatcher")?.GetValue(null);
            var invoke = dispT?.GetMethod("Invoke", new[] { prioT, typeof(Delegate) });
            if (disp != null && invoke != null) invoke.Invoke(disp, new object[] { Enum.Parse(prioT, "Background"), new Action(() => { }) });
            else if (source == "wpf") throw new InvalidOperationException("WPF Dispatcher.Invoke is not available to pump the UI");
        }
        if (source != "wpf") {
            var appT = Type.GetType("System.Windows.Forms.Application, System.Windows.Forms");
            var doEvents = appT?.GetMethod("DoEvents", Type.EmptyTypes);
            if (doEvents != null) doEvents.Invoke(null, null);
            else if (source == "control") throw new InvalidOperationException("WinForms Application.DoEvents is not available to pump the UI");
        }
    }

    /// <summary>After a camera move: ask the render manager for a render of the active view (RequestRender(renderer, true, true), the
    /// shot lookup) and invalidate the control, so a stopped model still repaints. Never runs the model. Returns "requested" or
    /// "failed: &lt;why&gt;".</summary>
    static string RequestRedraw(IBuilder app) {
        string step = "display";
        try {
            var display = ShotGet(app, "Display", step);
            step = "view";
            var view = ShotGet(display, "RenderingView", step) ?? (ShotGet(display, "RenderingViews", step) as System.Collections.IEnumerable)?.Cast<object>().FirstOrDefault()
                ?? throw new InvalidOperationException("no rendering view");
            step = "renderer";
            var renderer = ShotGet(view, "Renderer", step) ?? throw new InvalidOperationException("the rendering view has no Renderer");
            step = "render_manager";
            var rm = ShotGet(app, "RenderManager", step) ?? throw new InvalidOperationException("app.RenderManager is null");
            step = "request_render";
            var request = FindShotMethod(rm, "RequestRender", 3) ?? throw new InvalidOperationException("RenderManager has no RequestRender(renderer, bool, bool)");
            request.Invoke(rm, new object[] { renderer, true, true });
            step = "invalidate";
            var ctl = FindShotProp(renderer, "Control")?.GetValue(renderer);
            if (ctl != null) FindShotMethod(ctl, "Invalidate", 0)?.Invoke(ctl, null);
            return "requested";
        } catch (Exception e) {
            return $"failed: {step}: {e.GetBaseException().Message}";
        }
    }

    /// <summary>Resolve a save-copy name to &lt;Desktop&gt;\e3ddemos\&lt;name&gt;.demo3d. Refuses a name with a path
    /// separator, '..', a drive colon or an invalid file-name character, and always refuses mcp-base.</summary>
    static string ResolveDemoPath(string name) {
        if (string.IsNullOrWhiteSpace(name)) throw new ToolError(InvalidValue, "name is required. Nothing was written.");
        if (name.Contains("..") || name.IndexOfAny(new[] { '/', '\\', ':' }) >= 0 || name.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0)
            throw new ToolError(InvalidValue, "name must be a bare file name (no path separator or '..'). Nothing was written.");
        var bare = name.EndsWith(".demo3d", StringComparison.OrdinalIgnoreCase) ? name.Substring(0, name.Length - ".demo3d".Length) : name;
        if (string.Equals(bare.Trim(), "mcp-base", StringComparison.OrdinalIgnoreCase))
            throw new ToolError(InvalidValue, "mcp-base is protected and is never written. Nothing was written.");
        var dir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), "e3ddemos");
        return Path.Combine(dir, bare + ".demo3d");
    }

    /// <summary>Resolve an open_copy template. Null/blank gives &lt;Desktop&gt;\e3ddemos\e3d-ci-base.demo3d; an absolute path is used
    /// as given; a relative name/path is resolved against &lt;Desktop&gt;\e3ddemos and must stay inside it. .demo3d is added when
    /// missing and the file must exist (invalid_value otherwise).</summary>
    static string ResolveTemplatePath(string template) {
        var dir = Path.GetFullPath(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), "e3ddemos"));
        if (string.IsNullOrWhiteSpace(template)) return Path.Combine(dir, "e3d-ci-base.demo3d");
        var t = template.Trim();
        if (!t.EndsWith(".demo3d", StringComparison.OrdinalIgnoreCase)) t += ".demo3d";
        string full;
        if (Path.IsPathRooted(t)) {
            if (t.StartsWith("\\\\", StringComparison.Ordinal) || (t.Length > 2 && t[1] == ':' && (t[2] == '\\' || t[2] == '/'))) return t;
            throw new ToolError(InvalidValue, "template must be an absolute path or a name relative to e3ddemos. Nothing was opened.");
        }
        if (t.Contains("..") || t.IndexOf(':') >= 0)
            throw new ToolError(InvalidValue, "a relative template must stay inside e3ddemos (no '..' or drive). Nothing was opened.");
        try { full = Path.GetFullPath(Path.Combine(dir, t)); }
        catch (Exception e) when (e is ArgumentException || e is NotSupportedException || e is PathTooLongException) {
            throw new ToolError(InvalidValue, $"template is not a valid path: {e.Message} Nothing was opened.");
        }
        if (!full.StartsWith(dir + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
            throw new ToolError(InvalidValue, "a relative template must stay inside e3ddemos. Nothing was opened.");
        return full;
    }

    /// <summary>Resolve a caller-supplied screenshot path. Null/empty gives a fresh timestamped path; otherwise the
    /// path (relative to Documents, or absolute) must be a .png inside Documents\e3d-mcp\shots. Creates the folder.</summary>
    static string ResolveShotPath(string savePath) {
        if (string.IsNullOrWhiteSpace(savePath)) return NewShotPath();
        var docs = Environment.GetFolderPath(Environment.SpecialFolder.MyDocuments);
        var root = Path.GetFullPath(Path.Combine(docs, "e3d-mcp", "shots"));
        string full;
        try { full = Path.GetFullPath(Path.IsPathRooted(savePath) ? savePath : Path.Combine(docs, savePath)); }
        catch (Exception e) when (e is ArgumentException || e is NotSupportedException || e is PathTooLongException) {
            throw new ToolError(InvalidValue, $"savePath is not a valid path: {e.Message} Nothing was written.");
        }
        if (!full.StartsWith(root + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
            throw new ToolError(InvalidValue, $"savePath must be inside {root}. Nothing was written.");
        if (!string.Equals(Path.GetExtension(full), ".png", StringComparison.OrdinalIgnoreCase))
            throw new ToolError(InvalidValue, "savePath must end in .png. Nothing was written.");
        Directory.CreateDirectory(Path.GetDirectoryName(full));
        return full;
    }

    /// <summary>Resolve a recording name to Documents\e3d-mcp\recordings\&lt;name&gt;.raw3d. The name is bare (letters, digits,
    /// '.', '_', '-', at most 64, an optional .raw3d suffix); anything else is refused, and so is an existing file (never
    /// overwritten). Creates the folder.</summary>
    static string ResolveRecordingPath(string name) {
        if (string.IsNullOrWhiteSpace(name)) throw new ToolError(InvalidValue, "name is required. Nothing was started.");
        var bare = name.EndsWith(".raw3d", StringComparison.OrdinalIgnoreCase) ? name.Substring(0, name.Length - ".raw3d".Length) : name;
        if (bare.Length == 0 || bare.Length > 64 || bare.Contains("..") || !char.IsLetterOrDigit(bare[0]) || bare.Any(c => !(c < 128 && (char.IsLetterOrDigit(c) || c == '.' || c == '_' || c == '-'))) || bare.EndsWith("."))
            throw new ToolError(InvalidValue, "name must be a bare name of letters, digits, '.', '_' or '-' (max 64), no path separator or '..'. Nothing was started.");
        var dir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.MyDocuments), "e3d-mcp", "recordings");
        var full = Path.Combine(dir, bare + ".raw3d");
        if (File.Exists(full)) throw new ToolError(InvalidValue, $"{full} already exists and is never overwritten. Use another name. Nothing was started.");
        Directory.CreateDirectory(dir);
        return full;
    }

    /// <summary>Resolve a file under Documents\e3d-mcp\recordings: forward slashes become backslashes, a bare name or relative
    /// path is taken relative to that folder (an absolute path is kept as given), the extension must be
    /// <paramref name="ext"/>, the full path must stay inside the folder, and a new file (mustExist false) must not exist.
    /// For a new file the containing folder is created.</summary>
    static string ResolveRecordingFile(string path, string ext, string arg, bool mustExist) {
        if (string.IsNullOrWhiteSpace(path)) throw new ToolError(InvalidValue, $"{arg} is required. Nothing was written.");
        var root = Path.GetFullPath(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.MyDocuments), "e3d-mcp", "recordings"));
        var full = Path.GetFullPath(Path.Combine(root, path.Replace('/', '\\')));
        if (!full.StartsWith(root + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
            throw new ToolError(InvalidValue, $"{arg} must be inside {root}. Nothing was written.");
        if (!string.Equals(Path.GetExtension(full), ext, StringComparison.OrdinalIgnoreCase))
            throw new ToolError(InvalidValue, $"{arg} must end in {ext}. Nothing was written.");
        if (mustExist && !File.Exists(full)) throw new ToolError(InvalidValue, $"{full} does not exist. Nothing was written.");
        if (!mustExist && (File.Exists(full) || Directory.Exists(full))) throw new ToolError(InvalidValue, $"{full} already exists and is never overwritten. Use another name. Nothing was written.");
        if (!mustExist) Directory.CreateDirectory(Path.GetDirectoryName(full));
        return full;
    }

    /// <summary>Unzip the tN.* texture entries (t, digits, a dot, an extension) of a raw3d into a folder; an existing file of the
    /// same length is left alone. Returns how many tN.* files are in the folder afterwards.</summary>
    static int UnpackTextures(string rawPath, string materials) {
        var pattern = new System.Text.RegularExpressions.Regex(@"^t\d+\.[A-Za-z0-9]+$");
        int count = 0;
        using var zip = System.IO.Compression.ZipFile.OpenRead(rawPath);
        foreach (var entry in zip.Entries) {
            var name = entry.Name;
            if (entry.FullName != name || !pattern.IsMatch(name)) continue;
            Directory.CreateDirectory(materials);
            var target = Path.Combine(materials, name);
            if (!(File.Exists(target) && new FileInfo(target).Length == entry.Length)) {
                using var input = entry.Open();
                using var output = File.Create(target);
                input.CopyTo(output);
            }
            count++;
        }
        return count;
    }

    static string NewShotPath() {
        var dir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.MyDocuments), "e3d-mcp", "shots");
        Directory.CreateDirectory(dir);
        return Path.Combine(dir, DateTime.Now.ToString("yyyyMMdd-HHmmss-fff", Inv) + ".png");
    }

    /// <summary>Tag-server display name: IServer.ServerName, falling back (only when null or empty) to Configuration.Name via null-safe reflection, then the server's ToString().</summary>
    /// <summary>True when the visual is a load: the static PhysicsObject.IsLoad(v), falling back to (v as PhysicsObject)?.Props.IsLoad. Visual itself has no IsLoad member.</summary>
    static bool VisualIsLoad(Visual v) {
        if (v == null) return false;
        try { if (PhysicsObject.IsLoad(v)) return true; } catch (Exception) { }
        try { return (v as PhysicsObject)?.Props?.IsLoad ?? false; } catch (Exception) { return false; }
    }

    static string FactoryName(VisualFactory f) => f == null ? null : (string.IsNullOrEmpty(f.Name) ? f.GetType().Name : f.Name);

    static string HexColor(System.Drawing.Color c) => $"#{c.R:X2}{c.G:X2}{c.B:X2}";

    static System.Drawing.Color ParseHexColor(string s, string argName) {
        var t = s.Trim();
        if (t.Length != 7 || t[0] != '#' || !int.TryParse(t.Substring(1), System.Globalization.NumberStyles.AllowHexSpecifier, Inv, out var rgb))
            throw new ToolError(InvalidValue, $"{argName} must look like '#RRGGBB' (got '{s}'). Nothing was written.");
        return System.Drawing.Color.FromArgb(255, (rgb >> 16) & 255, (rgb >> 8) & 255, rgb & 255);
    }

    static string ServerName(IServer s) {
        // PRD 0016: IServer.ServerName is the name the user gave (PLC1); Configuration.Name is an obfuscated type name for some servers.
        var given = s?.ServerName;
        if (!string.IsNullOrEmpty(given)) return given;
        var cfg = s?.Configuration;
        var name = cfg?.GetType().GetProperty("Name")?.GetValue(cfg) as string;
        return string.IsNullOrEmpty(name) ? s?.ToString() : name;
    }

    static Visual FindV(IBuilder app, string name) {
        var d = app.Document;
        var v = d.FindVisualByName(name);
        if (v != null) return v;
        return d.Visuals.FirstOrDefault(x => string.Equals(x.FullName, name, StringComparison.OrdinalIgnoreCase) || string.Equals(x.FullName, "Scene." + name, StringComparison.OrdinalIgnoreCase) || x.FullName.EndsWith("." + name, StringComparison.OrdinalIgnoreCase));
    }

    /// <summary>unknown_property refusal listing the available property names (the service derives did_you_mean from them).</summary>
    static ToolError UnknownProp(Visual v, string name, PropertyDescriptorCollection pds, string tail) {
        var names = pds.Cast<PropertyDescriptor>().Select(x => x.Name).OrderBy(n => n, StringComparer.Ordinal).Take(200);
        return new ToolError(UnknownProperty, $"no property '{name}' on {v.Name} ({v.GetType().Name}). Available: [{string.Join(", ", names)}]. {tail}");
    }

    /// <summary>A resolved property: a TypeDescriptor property of the visual, a custom property stored on it (Store), a TypeDescriptor
    /// property of one of its aspects (Aspect, Target), or (Custom) a dynamic member the descriptor does not list.</summary>
    sealed class PropRef {
        public string Name; public PropertyDescriptor Pd; public bool Custom;
        /// <summary>Type name of the aspect that owns the property; Target is that aspect.</summary>
        public string Aspect; public object Target;
        /// <summary>True for a custom property read with GetCustomPropertyValue and written with SetCustomPropertyValue.</summary>
        public bool Store;
        public bool ReadOnly => Pd != null && Pd.IsReadOnly;
        public object Get(object v) => Store ? ((Visual)v).GetCustomPropertyValue(Name) : Pd != null ? Pd.GetValue(Target ?? v) : DynGet(v, Name);
        public void Set(object v, object x) {
            if (Store) SetCustomValue((Visual)v, Name, x);
            else if (Pd != null) Pd.SetValue(Target ?? v, x);
            else DynSet(v, Name, x);
        }
        /// <summary>Declared type for a descriptor property; the type of the CURRENT value for a custom one.</summary>
        public Type TypeOf(object v) => Pd != null ? Pd.PropertyType : (Get(v)?.GetType() ?? typeof(object));
    }

    /// <summary>SetCustomPropertyValue&lt;T&gt; with T the runtime type of the value (object for null).</summary>
    static void SetCustomValue(Visual v, string name, object x) {
        var m = typeof(Visual).GetMethods().First(mi => mi.Name == "SetCustomPropertyValue" && mi.IsGenericMethodDefinition && mi.GetParameters().Length == 2);
        m.MakeGenericMethod(x?.GetType() ?? typeof(object)).Invoke(v, new[] { (object)name, x });
    }

    /// <summary>Find a property: TypeDescriptor; a custom property of the visual (HasCustomProperty); a property of one of its aspects (AllAspects);
    /// a dynamic member (((dynamic)v).Name); else unknown_property.</summary>
    static PropRef ResolveProp(Visual v, PropertyDescriptorCollection pds, string name, string tail) {
        var pd = pds.Find(name, true);
        if (pd != null) return new PropRef { Name = name, Pd = pd };
        if (v.HasCustomProperty(name)) return new PropRef { Name = name, Store = true, Custom = true };
        foreach (var aspect in v.AllAspects) {
            var apd = aspect == null ? null : TypeDescriptor.GetProperties(aspect).Find(name, true);
            if (apd != null) return new PropRef { Name = name, Pd = apd, Target = aspect, Aspect = aspect.GetType().Name };
        }
        try { DynGet(v, name); return new PropRef { Name = name, Custom = true }; }
        catch (Microsoft.CSharp.RuntimeBinder.RuntimeBinderException) { }
        catch (KeyNotFoundException) { }
        throw UnknownProp(v, name, pds, tail);
    }

    static object DynGet(object v, string name) {
        var site = System.Runtime.CompilerServices.CallSite<Func<System.Runtime.CompilerServices.CallSite, object, object>>.Create(
            Microsoft.CSharp.RuntimeBinder.Binder.GetMember(Microsoft.CSharp.RuntimeBinder.CSharpBinderFlags.None, name, typeof(E3dBridgeTools),
                new[] { Microsoft.CSharp.RuntimeBinder.CSharpArgumentInfo.Create(Microsoft.CSharp.RuntimeBinder.CSharpArgumentInfoFlags.None, null) }));
        return site.Target(site, v);
    }

    static void DynSet(object v, string name, object value) {
        var none = Microsoft.CSharp.RuntimeBinder.CSharpArgumentInfoFlags.None;
        var site = System.Runtime.CompilerServices.CallSite<Func<System.Runtime.CompilerServices.CallSite, object, object, object>>.Create(
            Microsoft.CSharp.RuntimeBinder.Binder.SetMember(Microsoft.CSharp.RuntimeBinder.CSharpBinderFlags.None, name, typeof(E3dBridgeTools),
                new[] { Microsoft.CSharp.RuntimeBinder.CSharpArgumentInfo.Create(none, null), Microsoft.CSharp.RuntimeBinder.CSharpArgumentInfo.Create(none, null) }));
        site.Target(site, v, value);
    }

    /// <summary>Text to the property's type: Vector3 via ParseVec '(x,y,z)', string as is, else the type converter, else Convert.ChangeType. Shared by set_props and set_many.</summary>
    static object Converted(PropertyDescriptor pd, string text) => ConvertText(pd.PropertyType, pd.Converter, text, pd.Name);

    static object ConvertText(Type type, TypeConverter conv, string text, string name) {
        if (type == typeof(Vector3)) return ParseVec(text, name);
        if (type == typeof(string)) return text;
        if (conv != null && conv.CanConvertFrom(typeof(string))) return conv.ConvertFromInvariantString(text);
        return Convert.ChangeType(text, type, Inv);
    }

    /// <summary>Convert for a write (a custom member converts to the type of its current value); a failure is invalid_value naming the type and, for enums, the allowed values.</summary>
    static object ConvertedFor(PropRef p, Visual v, string text, string label) {
        var type = p.TypeOf(v);
        try {
            if (p.Pd != null) return Converted(p.Pd, text);
            if (p.Get(v) == null) throw new InvalidOperationException("current value is null so its type is unknown");
            return ConvertText(type, TypeDescriptor.GetConverter(type), text, p.Name);
        } catch (Exception e) {
            var allowed = type.IsEnum ? " Allowed: [" + string.Join(", ", Enum.GetNames(type)) + "]." : "";
            throw new ToolError(InvalidValue, $"'{text}' is not a valid {type.Name} for '{label}' ({e.GetBaseException().Message}).{allowed} Nothing was written.");
        }
    }

    /// <summary>Read-back check: Color by ToArgb(), Vector3 per component within 1e-4, everything else Equals or equal text.</summary>
    static bool SameValue(object after, object want) {
        if (after is System.Drawing.Color ca && want is System.Drawing.Color cw) return ca.ToArgb() == cw.ToArgb();
        if (after is Vector3 va && want is Vector3 vw) return Math.Abs(va.X - vw.X) <= 1e-4 && Math.Abs(va.Y - vw.Y) <= 1e-4 && Math.Abs(va.Z - vw.Z) <= 1e-4;
        return Equals(after, want) || Fmt(after) == Fmt(want);
    }

    static string Vec(Vector3 v) => FormattableString.Invariant($"({v.X:0.###},{v.Y:0.###},{v.Z:0.###})");

    static Vector3 ParseVec(string s, string argName) {
        try {
            var p = s.Trim('(', ')', ' ').Split(',').Select(x => float.Parse(x.Trim(), Inv)).ToArray();
            if (p.Length != 3) throw new FormatException("expected 3 components");
            return new Vector3(p[0], p[1], p[2]);
        } catch (Exception e) { throw new ToolError(InvalidValue, $"{argName} must look like '(x,y,z)' in metres ({e.Message}). Nothing was changed."); }
    }

    static string Fmt(object v) => FormatValue(v);

    static bool Compare(object val, string op, string rhs) {
        if (val == null) return op == "==" ? rhs == "null" : op == "!=" && rhs != "null";
        if (val is bool b && bool.TryParse(rhs, out var rb)) return op == "==" ? b == rb : op == "!=" && b != rb;
        if (double.TryParse(Convert.ToString(val, Inv), System.Globalization.NumberStyles.Float, Inv, out var x) && double.TryParse(rhs, System.Globalization.NumberStyles.Float, Inv, out var y))
            return op switch { "==" => x == y, "!=" => x != y, ">=" => x >= y, "<=" => x <= y, ">" => x > y, "<" => x < y, _ => false };
        var sv = Convert.ToString(val, Inv); var r = rhs.Trim('"', '\'');
        return op == "==" ? string.Equals(sv, r, StringComparison.OrdinalIgnoreCase) : op == "!=" && !string.Equals(sv, r, StringComparison.OrdinalIgnoreCase);
    }

    static string FormatValue(object v) => v switch {
        null => "null",
        Vector3 vec => FormattableString.Invariant($"({vec.X},{vec.Y},{vec.Z})"),
        Array a => "[" + string.Join(",", a.Cast<object>().Select(FormatValue)) + "]",
        IFormattable f => f.ToString(null, Inv),
        _ => v.ToString()
    };
}

// Custom skill provider. Skills are served by the e3d-mcp service (Rockwell's custom-skill resources are
// unreachable, FINDINGS P9), so no skill directory is returned yet. The method is kept so the provider
// registration stays in place; 19.2.1 treats a returned path as a ROOT of skill folders.
public class E3dBridgeSkills {
    [McpSkillProvider]
    public static string GetE3dBridgeSkill() => null;
}
