// PidProcess: the pH and lime model script of PRD 0020 (task C). It runs on one host visual and, every dt_s seconds of
// model time, reads flows and tank volumes from other visuals, keeps one concentration per tank zone, turns the
// concentration of an analysed tank into a pH reading (curve, dead time, first-order lag) and mirrors scaled values
// onto other properties. The arithmetic is the one of service/pid_process.py reference_step, which mirrors the PRD 0019
// process.Tank and process.Lag; the unit tests in service/tests/test_pid_process.py compare the two.
//
// Everything it needs is the JSON text of its Config property (schema "e3d-pid-process/1", written by the e3d-mcp
// service); Status reports "idle", "running ..." or "error: ...". No dynamic; JSON is read with System.Text.Json only.
// Time is model time: the loop waits Wait.ForSeconds(dt_s) (a power of two, so the model clock adds it exactly).
using System;
using System.Collections;
using System.Collections.Generic;
using System.ComponentModel;
using System.Globalization;
using System.Text.Json;
using Demo3D.Native;
using Demo3D.Visuals;

namespace Demo3D.Components {

[Auto] public class PidProcess {

    const string SchemaName = "e3d-pid-process/1";
    /// <summary>The custom property an analyser visual gets: the pH reading (clamped to the analyser's range).</summary>
    const string PvProperty = "PV";
    /// <summary>The property read from every tank visual: its current volume in m3.</summary>
    const string VolumeProperty = "CurrentVolume";
    /// <summary>Same as process.EPS: volumes and flows below this are zero.</summary>
    const double Eps = 1e-9;
    /// <summary>Status is refreshed every this many steps while running.</summary>
    const int StatusEvery = 64;
    static readonly CultureInfo Inv = CultureInfo.InvariantCulture;

    [Auto, Category("PidProcess"), Description("JSON config (schema e3d-pid-process/1), written by the e3d-mcp service. Read when the model starts.")]
    public SimplePropertyValue<string> Config;

    [Auto, Category("PidProcess"), ReadOnly(true), Description("idle, running or error: <what went wrong>.")]
    public SimplePropertyValue<string> Status;

    // ---- model ----

    /// <summary>A property of a visual, read as a number.</summary>
    sealed class Port {
        readonly Visual v;
        readonly string name;
        readonly PropertyDescriptor pd;

        public Port(Visual visual, string propertyName) {
            v = visual;
            name = propertyName;
            pd = TypeDescriptor.GetProperties(visual).Find(propertyName, true);
            if (pd == null && !visual.HasCustomProperty(propertyName))
                throw new InvalidOperationException("'" + visual.Name + "' has no property '" + propertyName + "'");
        }

        public double Read() {
            object o = pd != null ? pd.GetValue(v) : v.GetCustomPropertyValue(name);
            double x;
            if (o is double d) x = d;
            else if (o is IConvertible) x = Convert.ToDouble(o, Inv);
            else x = double.Parse(Convert.ToString(o, Inv), NumberStyles.Float, Inv);
            if (double.IsNaN(x) || double.IsInfinity(x))
                throw new InvalidOperationException("'" + v.Name + "." + name + "' is not a finite number");
            return x;
        }
    }

    /// <summary>A number written to a property of a visual (a custom property, or a writable built-in one).</summary>
    sealed class Output {
        readonly Visual v;
        readonly string name;
        readonly PropertyDescriptor pd;

        public Output(Visual visual, string propertyName) {
            v = visual;
            name = propertyName;
            if (!visual.HasCustomProperty(propertyName)) {
                pd = TypeDescriptor.GetProperties(visual).Find(propertyName, true);
                if (pd == null || pd.IsReadOnly)
                    throw new InvalidOperationException("'" + visual.Name + "." + propertyName + "' cannot be written");
            }
        }

        public void Set(double x) {
            if (pd != null) pd.SetValue(v, Convert.ChangeType(x, pd.PropertyType, Inv));
            else v.SetCustomPropertyValue(name, x);
        }
    }

    sealed class Inflow {
        public Port Flow;
        public double Scale;
        public double Conc;
        public int ConcTank = -1;
        public double LagTau;
        public bool LagSet;
        public double LagY;
        public double Q;
    }

    sealed class TankModel {
        public string Name;
        public int Zones;
        /// <summary>Optional start concentration ("c0"): every zone starts here instead of at the mixed inflow.</summary>
        public bool HasC0;
        public double C0;
        public Inflow[] Inflows;
        public Port Volume;
        public double[] C;
        public double Last;
        public double V;
        public double VPrev;
    }

    sealed class Analyser {
        public Output Pv;
        public int Tank;
        public int Zone;
        public double Tau;
        public int N;
        public double Lo;
        public double Hi;
        public double[] Cx;
        public double[] Cy;
        public bool Started;
        public double Y;
        public Queue<double> Buf;
    }

    sealed class Mirror {
        public Port From;
        public Output To;
        public double Scale;
        public double Offset;
    }

    double dt;
    string scalar;
    TankModel[] tanks;
    Analyser[] analysers;
    Mirror[] mirrors;
    bool started;
    bool running;
    long steps;

    /// <summary>The visual this script runs on (a plain [Auto] class has no NativeObject base to ask).</summary>
    readonly Visual host;

    public PidProcess(Visual sender) {
        host = sender;
    }

    [Auto] void OnReset(Visual sender) {
        running = false;
        started = false;
        steps = 0;
        tanks = null;
        analysers = null;
        mirrors = null;
        Status.Value = "idle";
    }

    [Auto] IEnumerable OnInitialize(Visual sender) {
        if (!Load()) yield break;
        while (running) {
            yield return Wait.ForSeconds(dt);
            if (!Tick()) yield break;
        }
    }

    // ---- config ----

    /// <summary>Parse Config and resolve every visual and property; false (with Status set) when it cannot run.</summary>
    bool Load() {
        running = false;
        started = false;
        steps = 0;
        string text = Config.Value;
        if (string.IsNullOrWhiteSpace(text)) {
            Status.Value = "idle: Config is empty";
            return false;
        }
        try {
            using (JsonDocument doc = JsonDocument.Parse(text)) {
                JsonElement root = doc.RootElement;
                if (Str(root, "schema") != SchemaName) throw new FormatException("schema must be " + SchemaName);
                double step = Num(root, "dt_s");
                if (!(step > 0.0)) throw new FormatException("dt_s must be positive");
                scalar = Str(root, "scalar");

                var index = new Dictionary<string, int>();
                var tankList = new List<TankModel>();
                foreach (JsonElement t in Arr(root, "tanks").EnumerateArray()) {
                    var tm = new TankModel();
                    tm.Name = Str(t, "visual");
                    tm.Zones = (int)Num(t, "zones");
                    if (tm.Zones < 1) throw new FormatException("zones of '" + tm.Name + "' must be at least 1");
                    if (t.TryGetProperty("c0", out JsonElement _)) {
                        tm.C0 = Num(t, "c0");
                        tm.HasC0 = true;
                    }
                    tm.Volume = new Port(FindVisual(tm.Name), VolumeProperty);
                    var inflows = new List<Inflow>();
                    foreach (JsonElement f in Arr(t, "inflows").EnumerateArray()) {
                        var inf = new Inflow();
                        JsonElement flow = Get(f, "flow");
                        inf.Flow = new Port(FindVisual(Str(flow, "visual")), Str(flow, "property"));
                        inf.Scale = Num(flow, "scale");
                        JsonElement conc = Get(f, "conc");
                        if (conc.ValueKind == JsonValueKind.Number) {
                            inf.Conc = conc.GetDouble();
                        } else {
                            string up = Str(conc, "tank");
                            if (!index.TryGetValue(up, out inf.ConcTank))
                                throw new FormatException("tank '" + up + "' must come before '" + tm.Name + "'");
                        }
                        inf.LagTau = OptNum(f, "lag_tau_s", 0.0);
                        inflows.Add(inf);
                    }
                    tm.Inflows = inflows.ToArray();
                    index[tm.Name] = tankList.Count;
                    tankList.Add(tm);
                }

                var anList = new List<Analyser>();
                foreach (JsonElement a in Arr(root, "analysers").EnumerateArray()) {
                    var an = new Analyser();
                    if (Str(a, "property") != PvProperty) throw new FormatException("analyser property must be " + PvProperty);
                    Visual av = FindVisual(Str(a, "visual"));
                    if (!av.HasCustomProperty(PvProperty))
                        av.AddCustomProperty(PvProperty, typeof(double), 0.0, "pH reading of PidProcess (clamped to the analyser range).");
                    an.Pv = new Output(av, PvProperty);
                    string tn = Str(a, "tank");
                    if (!index.TryGetValue(tn, out an.Tank)) throw new FormatException("analyser tank '" + tn + "' is not in tanks");
                    an.Zone = (int)Num(a, "zone");
                    if (an.Zone < 1 || an.Zone > tankList[an.Tank].Zones) throw new FormatException("analyser zone " + an.Zone + " is outside tank '" + tn + "'");
                    an.Tau = Num(a, "tau_s");
                    an.N = (int)Math.Round(Num(a, "dead_s") / step, MidpointRounding.ToEven);
                    an.Lo = Num(a, "eng_lo");
                    an.Hi = Num(a, "eng_hi");
                    var xs = new List<double>();
                    var ys = new List<double>();
                    foreach (JsonElement p in Arr(a, "curve").EnumerateArray()) {
                        if (p.ValueKind != JsonValueKind.Array || p.GetArrayLength() != 2) throw new FormatException("curve entries must be [x, y]");
                        xs.Add(p[0].GetDouble());
                        ys.Add(p[1].GetDouble());
                    }
                    if (xs.Count < 2) throw new FormatException("curve needs at least two points");
                    an.Cx = xs.ToArray();
                    an.Cy = ys.ToArray();
                    anList.Add(an);
                }

                var mirrorList = new List<Mirror>();
                foreach (JsonElement m in Arr(root, "mirrors").EnumerateArray()) {
                    var mi = new Mirror();
                    Visual mv = FindVisual(Str(m, "visual"));
                    mi.From = new Port(mv, Str(m, "from"));
                    string to = Str(m, "to");
                    if (!mv.HasCustomProperty(to) && TypeDescriptor.GetProperties(mv).Find(to, true) == null)
                        mv.AddCustomProperty(to, typeof(double), 0.0, "Mirrored by PidProcess.");
                    mi.To = new Output(mv, to);
                    mi.Scale = Num(m, "scale");
                    mi.Offset = OptNum(m, "offset", 0.0);
                    mirrorList.Add(mi);
                }

                dt = step;
                tanks = tankList.ToArray();
                analysers = anList.ToArray();
                mirrors = mirrorList.ToArray();
            }
        } catch (Exception ex) {
            Status.Value = "error: " + ex.Message;
            return false;
        }
        running = true;
        Status.Value = "running: " + tanks.Length + " tank(s), " + analysers.Length + " analyser(s), scalar " + scalar;
        return true;
    }

    Visual FindVisual(string name) {
        Visual v = host.Document.FindVisualByName(name);
        if (v == null) throw new InvalidOperationException("no visual named '" + name + "'");
        return v;
    }

    static JsonElement Get(JsonElement e, string key) {
        if (e.ValueKind != JsonValueKind.Object || !e.TryGetProperty(key, out JsonElement v))
            throw new FormatException("missing \"" + key + "\"");
        return v;
    }

    static JsonElement Arr(JsonElement e, string key) {
        JsonElement v = Get(e, key);
        if (v.ValueKind != JsonValueKind.Array) throw new FormatException("\"" + key + "\" must be a list");
        return v;
    }

    static string Str(JsonElement e, string key) {
        JsonElement v = Get(e, key);
        if (v.ValueKind != JsonValueKind.String) throw new FormatException("\"" + key + "\" must be text");
        return v.GetString();
    }

    static double Num(JsonElement e, string key) {
        JsonElement v = Get(e, key);
        if (v.ValueKind != JsonValueKind.Number) throw new FormatException("\"" + key + "\" must be a number");
        return v.GetDouble();
    }

    static double OptNum(JsonElement e, string key, double fallback) {
        return e.ValueKind == JsonValueKind.Object && e.TryGetProperty(key, out JsonElement _) ? Num(e, key) : fallback;
    }

    // ---- stepping ----

    bool Tick() {
        try {
            Step();
            steps++;
            if (steps % StatusEvery == 0) Status.Value = "running: step " + steps;
            return true;
        } catch (Exception ex) {
            running = false;
            Status.Value = "error: " + ex.Message;
            return false;
        }
    }

    double InflowConc(Inflow inf) {
        return inf.ConcTank >= 0 ? tanks[inf.ConcTank].Last : inf.Conc;
    }

    /// <summary>One step, exactly as reference_step in service/pid_process.py.</summary>
    void Step() {
        foreach (TankModel tk in tanks) {
            tk.V = Math.Max(0.0, tk.Volume.Read());
            foreach (Inflow inf in tk.Inflows) inf.Q = Math.Max(0.0, inf.Flow.Read() * inf.Scale);
        }
        if (!started) {
            foreach (TankModel tk in tanks) {
                double mix;
                if (tk.HasC0) {
                    mix = tk.C0;
                } else {
                    double qSum = 0.0, sSum = 0.0;
                    foreach (Inflow inf in tk.Inflows) {
                        qSum += inf.Q;
                        sSum += inf.Q * InflowConc(inf);
                    }
                    mix = qSum > Eps ? sSum / qSum : (tk.Inflows.Length > 0 ? InflowConc(tk.Inflows[0]) : 0.0);
                }
                tk.C = new double[tk.Zones];
                for (int j = 0; j < tk.Zones; j++) tk.C[j] = mix;
                tk.Last = mix;
                tk.VPrev = tk.V;
            }
            started = true;
        }
        foreach (TankModel tk in tanks) tk.Last = tk.C[tk.Zones - 1];
        foreach (TankModel tk in tanks) {
            double qIn = 0.0, sSum = 0.0;
            foreach (Inflow inf in tk.Inflows) {
                double conc = InflowConc(inf);
                if (inf.LagTau > 0.0) {
                    double y = inf.LagSet ? inf.LagY : conc;
                    inf.LagY = y + (conc - y) * (1.0 - Math.Exp(-dt / inf.LagTau));
                    inf.LagSet = true;
                    conc = inf.LagY;
                }
                qIn += inf.Q;
                sSum += inf.Q * conc;
            }
            double[] old = (double[])tk.C.Clone();
            double v0 = tk.VPrev / tk.Zones, v1 = tk.V / tk.Zones;
            for (int j = 0; j < tk.Zones; j++) {
                double target = j == 0 ? (qIn > Eps ? sSum / qIn : 0.0) : old[j - 1];
                tk.C[j] = ZoneStep(old[j], target, qIn, v0, v1);
            }
            tk.VPrev = tk.V;
        }
        foreach (Analyser an in analysers) {
            double x = Interp(an.Cx, an.Cy, tanks[an.Tank].C[an.Zone - 1]);
            if (!an.Started) {
                an.Y = x;
                an.Buf = new Queue<double>();
                for (int i = 0; i < an.N; i++) an.Buf.Enqueue(an.Y);
                an.Started = true;
            }
            if (an.N > 0) {
                an.Buf.Enqueue(x);
                x = an.Buf.Dequeue();
            }
            an.Y = an.Tau <= 0.0 ? x : an.Y + (x - an.Y) * (1.0 - Math.Exp(-dt / an.Tau));
            an.Pv.Set(an.Y < an.Lo ? an.Lo : an.Y > an.Hi ? an.Hi : an.Y);
        }
        foreach (Mirror m in mirrors) m.To.Set(m.From.Read() * m.Scale + m.Offset);
    }

    /// <summary>One zone as process.Tank.step: exact exponential update at the mean volume; a dry zone takes the inflow.</summary>
    double ZoneStep(double c, double target, double qIn, double v0, double v1) {
        if (qIn > Eps && v1 > Eps) return c + (target - c) * (1.0 - Math.Exp(-qIn * dt / Math.Max(0.5 * (v0 + v1), Eps)));
        if (qIn > Eps) return target;
        return c;
    }

    /// <summary>Piecewise linear curve; outside the ends the end value holds (process.interp_curve).</summary>
    static double Interp(double[] xs, double[] ys, double x) {
        int n = xs.Length;
        if (x <= xs[0]) return ys[0];
        if (x >= xs[n - 1]) return ys[n - 1];
        for (int i = 1; i < n; i++) {
            if (x <= xs[i]) {
                double x0 = xs[i - 1], y0 = ys[i - 1], x1 = xs[i], y1 = ys[i];
                return x1 == x0 ? y0 : y0 + (y1 - y0) * (x - x0) / (x1 - x0);
            }
        }
        return ys[n - 1];
    }
}

}
