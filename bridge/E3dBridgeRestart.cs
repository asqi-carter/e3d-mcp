// E3dBridgeRestart: a one-test script project that lets the e3d-mcp service restart Emulate3D's web server
// when no e3db_* tool is left to do it (after a document open, or after a restart that followed a failed compile).
// The service compiles this project, writes the arm file, then calls the built-in run_scripted_tests.
//
// Safety rules:
//  * The test does nothing unless the arm file %LOCALAPPDATA%\e3d-mcp\bridge-restart.arm exists, holds JSON
//    {"nonce": "...", "created_utc": "..."} and is younger than two minutes. It deletes the file first, so a
//    later scripted-test run (by anyone) cannot restart the server again.
//  * It never throws: every failure is swallowed and the test passes.
//  * The restart runs on the UI thread after a short delay (same pattern as E3dbRestartMcp), so this test run can
//    return its output before the server goes down. The service looks for the nonce line in that output.
using System;
using System.IO;
using System.Text.Json;
using System.Threading.Tasks;
using Demo3D.TestRunner;
using NUnit.Framework;

public class E3dBridgeRestartTests : Emulate3DTestFixture {

    /// <summary>Arm-file age limit.</summary>
    static readonly TimeSpan MaxArmAge = TimeSpan.FromMinutes(2);
    /// <summary>Delay before the restart, so run_scripted_tests can reply first.</summary>
    const int RestartDelayMs = 1500;

    [Emulate3DTest]
    public void RestartWebServerWhenArmed() {
        try {
            var nonce = TakeArm();
            if (nonce == null) return;
            TestContext.WriteLine("e3d-bridge-restart nonce=" + nonce);
            var app = App;
            _ = Task.Run(async () => {
                try {
                    await Task.Delay(RestartDelayMs);
                    _ = app.BeginInvoke(new Func<Task>(() => app.WebConfiguration.RestartServerAsync()), null);
                } catch (Exception) { /* nothing to report to; the service polls for the bridge */ }
            });
        } catch (Exception) { /* never throw: an unarmed or broken run must pass */ }
    }

    /// <summary>Read and delete the arm file. Returns the nonce when the file was valid and fresh, else null.</summary>
    static string TakeArm() {
        var local = Environment.GetEnvironmentVariable("LOCALAPPDATA");
        if (string.IsNullOrEmpty(local)) return null;
        var path = Path.Combine(local, "e3d-mcp", "bridge-restart.arm");
        if (!File.Exists(path)) return null;
        string text;
        try { text = File.ReadAllText(path); }
        finally { try { File.Delete(path); } catch (Exception) { } }
        using var doc = JsonDocument.Parse(text);
        var root = doc.RootElement;
        if (root.ValueKind != JsonValueKind.Object) return null;
        if (!root.TryGetProperty("nonce", out var n) || n.ValueKind != JsonValueKind.String) return null;
        if (!root.TryGetProperty("created_utc", out var c) || c.ValueKind != JsonValueKind.String) return null;
        if (!DateTimeOffset.TryParse(c.GetString(), System.Globalization.CultureInfo.InvariantCulture,
                System.Globalization.DateTimeStyles.AssumeUniversal, out var created)) return null;
        var age = DateTimeOffset.UtcNow - created;
        if (age > MaxArmAge || age < TimeSpan.FromMinutes(-1)) return null;
        var nonce = n.GetString();
        return string.IsNullOrWhiteSpace(nonce) ? null : nonce;
    }
}
