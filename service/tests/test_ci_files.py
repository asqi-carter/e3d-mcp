"""Text-level checks of the CI files (the live run is operator-side)."""
import json
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

GATE_NAMES = [
    "checkout_install",
    "service_restart_version",
    "demo3d_responding",
    "document_open_bridge_ensure",
    "live_contract_checks",
]


def test_ps1_contains_all_gate_names():
    ps1 = (ROOT / "ci" / "validate-win.ps1").read_text(encoding="utf-8")
    for name in GATE_NAMES:
        assert name in ps1, name
    assert "RESULT_JSON:" in ps1


def test_ps1_default_python_is_the_install_venv_unless_overridden():
    ps1 = (ROOT / "ci" / "validate-win.ps1").read_text(encoding="utf-8")
    assert "$VenvPy" in ps1 and "e3d-mcp\\venv\\Scripts\\python.exe" in ps1
    assert "$env:E3D_CI_PYTHON" in ps1
    # overridable first, then the venv python when it exists, else PATH python
    assert ps1.index("$env:E3D_CI_PYTHON") < ps1.index("Test-Path $VenvPy") < ps1.index("'python' }")
    # the venv and launcher live outside the checkout (%LOCALAPPDATA%\\e3d-mcp), so the gate-1 clean needs no excludes for them
    assert "'-e', '.venv'" not in ps1 and "'-e', 'run-e3d-mcp.cmd'" not in ps1


def test_mcpcall_is_stdlib_only_and_targets_service():
    import ast
    src = (ROOT / "ci" / "mcpcall.py").read_text(encoding="utf-8")
    assert "http://127.0.0.1:8786/mcp" in src
    import sys
    mods = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            mods.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            mods.add((node.module or "").split(".")[0])
    assert mods <= set(sys.stdlib_module_names), mods - set(sys.stdlib_module_names)


def _fake_bin(tmp_path, ssh_body):
    log = tmp_path / "calls.log"
    ssh = tmp_path / "fake-ssh"
    ssh.write_text("#!/usr/bin/env bash\n" + f'echo "ssh $*" >> "{log}"\n' + ssh_body + "\n", encoding="utf-8")
    scp = tmp_path / "fake-scp"
    scp.write_text("#!/usr/bin/env bash\n" + f'echo "scp $*" >> "{log}"\n', encoding="utf-8")
    for p in (ssh, scp):
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return ssh, scp, log


def _run_wrapper(tmp_path, ssh_body):
    ssh, scp, log = _fake_bin(tmp_path, ssh_body)
    env = dict(os.environ, SSH_BIN=str(ssh), SCP_BIN=str(scp), E3D_HOST="fake-host",
               E3D_CI_DIR="C:/Users/example/e3d-ci", E3D_CI_CONFIG=str(tmp_path / "missing.env"))
    proc = subprocess.run(["bash", str(ROOT / "ci" / "win-validate.sh"), "abc1234"],
                          env=env, capture_output=True, text=True, timeout=60)
    return proc, log.read_text(encoding="utf-8")


def test_wrapper_exits_2_without_result_line_and_cleans_up(tmp_path):
    proc, calls = _run_wrapper(tmp_path, 'echo "driver blew up"')
    assert proc.returncode == 2
    assert "Remove-Item" in calls.splitlines()[-1]
    assert "validate-win-" in calls and "mcpcall-" in calls


def test_wrapper_maps_last_result_line_to_exit_status(tmp_path):
    ok = json.dumps({"sha": "abc1234", "gates": [], "ok": True})
    bad = json.dumps({"sha": "abc1234", "gates": [], "ok": False})
    body_pass = f"if echo \"$*\" | grep -q -- '-File'; then echo 'RESULT_JSON:{bad}'; echo 'RESULT_JSON:{ok}'; fi"
    proc, _ = _run_wrapper(tmp_path, body_pass)
    assert proc.returncode == 0
    (tmp_path / "calls.log").unlink()
    body_fail = f"if echo \"$*\" | grep -q -- '-File'; then echo 'RESULT_JSON:{ok}'; echo 'RESULT_JSON:{bad}'; fi"
    proc, _ = _run_wrapper(tmp_path, body_fail)
    assert proc.returncode == 1


def test_wrapper_does_not_single_quote_ssh_driver_args_for_cmd_exe(tmp_path):
    ssh_body = 'if echo "$*" | grep -q -- "-File"; then echo "RESULT_JSON:{\\"ok\\": true}"; fi'
    proc, calls = _run_wrapper(tmp_path, ssh_body)
    assert proc.returncode == 0
    line = next(l for l in calls.splitlines() if "-ExecutionPolicy" in l)
    assert "'" not in line
    assert re.search(r"-File \S+/validate-win-\S+\.ps1 -Sha abc1234 -McpCall \S+/mcpcall-\S+\.py$", line)
    src = (ROOT / "ci" / "win-validate.sh").read_text(encoding="utf-8")
    for flag in ("-File", "-Sha", "-McpCall"):
        assert f"{flag} '" not in src


def test_ci_readme_documents_unquoted_args_and_stop_helper():
    text = (ROOT / "ci" / "README.md").read_text(encoding="utf-8")
    assert "Stop-E3dService" in text
    assert "cmd.exe" in text
    assert "unquoted" in text


def test_ci_readme_documents_gate5_property_and_parent_chain_stop():
    text = (ROOT / "ci" / "README.md").read_text(encoding="utf-8")
    assert "E3D_CI_PROPERTY" in text and "defaults to `Width`" in text
    assert "read-only; set E3D_CI_PROPERTY to a writable property" in text
    assert "e3d-ci-base" in text
    for token in ["ParentProcessId", "Win32_Process", "5 levels", "taskkill /T /F /PID", "Python312"]:
        assert token in text, token


def test_ps1_gate5_property_default_is_overridable():
    ps1 = (ROOT / "ci" / "validate-win.ps1").read_text(encoding="utf-8")
    assert "$CiProp    = if ($env:E3D_CI_PROPERTY) { $env:E3D_CI_PROPERTY } else { 'Width' }" in ps1


def test_ci_default_property_width():
    ps1 = (ROOT / "ci" / "validate-win.ps1").read_text(encoding="utf-8")
    assert "else { 'Width' }" in ps1 and "'Speed'" not in ps1
    assert "readonly_property" in ps1
    assert "read-only; set E3D_CI_PROPERTY to a writable property" in ps1


def test_ps1_stop_helper_kills_topmost_venv_ancestor_tree():
    ps1 = (ROOT / "ci" / "validate-win.ps1").read_text(encoding="utf-8")
    block = ps1[ps1.index("function Stop-E3dService"):ps1.index("function Call-Mcp")]
    assert "Win32_Process" in block and "ParentProcessId" in block and "$level -le 5" in block
    assert "taskkill.exe /T /F /PID $top.ProcessId" in block
    assert "Stop-Process" not in block


def test_ps1_gate4_saves_a_copy_before_open_and_names_both_calls():
    ps1 = (ROOT / "ci" / "validate-win.ps1").read_text(encoding="utf-8")
    g4 = ps1[ps1.index("# ---- Gate 4"):ps1.index("Add-Gate $G4 $ok $detail")]
    save = g4.index("action = 'save_copy'; name = 'ci-gate4'; overwrite = $true")
    assert "Call-Mcp 'e3d_document'" in g4[save - 40:save]
    assert save < g4.index("action = 'open'")
    detail = re.search(r'\$detail = "(e3d_document save_copy name=ci-gate4 overwrite=true[^"]*)"', g4)
    assert detail and "e3d_document open" in detail.group(1)


def test_ps1_gate5_saves_ci_gate5():
    ps1 = (ROOT / "ci" / "validate-win.ps1").read_text(encoding="utf-8")
    g5 = ps1[ps1.index("# ---- Gate 5"):]
    save = g5.index("action = 'save_copy'; name = 'ci-gate5'; overwrite = $true")
    assert "Call-Mcp 'e3d_document'" in g5[save - 40:save]
    assert save > g5.index("# 5e")  # last step of the gate
    assert g5.index("Add-Gate $G5 $true") > save
    tail = g5[save:g5.index("if ($fails.Count -eq 0)")]
    assert "$fails" not in tail  # a failed save is a note, not a gate failure


def _load_mcpcall():
    import importlib.util
    spec = importlib.util.spec_from_file_location("mcpcall_under_test", ROOT / "ci" / "mcpcall.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_mcpcall_timeout_default_env_and_flag(monkeypatch):
    mc = _load_mcpcall()
    seen = []

    class Fake:
        def __init__(self, url, timeout_s):
            seen.append(timeout_s)

        def initialize(self):
            pass

        def call_tool(self, tool, args):
            return {"ok": True}

    monkeypatch.setattr(mc, "Client", Fake)
    monkeypatch.delenv("E3D_MCP_TIMEOUT_S", raising=False)
    assert mc.main(["t"]) == 0 and seen[-1] == 1800.0
    monkeypatch.setenv("E3D_MCP_TIMEOUT_S", "42")
    assert mc.main(["t"]) == 0 and seen[-1] == 42.0
    assert mc.main(["--timeout", "7.5", "t", "{}"]) == 0 and seen[-1] == 7.5
    assert mc.main(["--timeout=9", "t"]) == 0 and seen[-1] == 9.0


@pytest.mark.parametrize("argv,env", [
    (["--timeout", "abc", "t"], None), (["--timeout", "0", "t"], None), (["--timeout", "-3", "t"], None),
    (["--timeout", "nan", "t"], None), (["--timeout"], None), (["t"], "soon"), (["t"], "-1"),
])
def test_mcpcall_bad_timeout_is_usage_error_exit_2(monkeypatch, capsys, argv, env):
    mc = _load_mcpcall()
    monkeypatch.delenv("E3D_MCP_TIMEOUT_S", raising=False)
    if env is not None:
        monkeypatch.setenv("E3D_MCP_TIMEOUT_S", env)
    monkeypatch.setattr(mc, "Client", lambda *a, **k: pytest.fail("must not connect"))
    assert mc.main(argv) == 2
    assert "timeout" in capsys.readouterr().err


def test_mcpcall_timeout_error_names_seconds_and_flag(monkeypatch, capsys):
    import socket
    mc = _load_mcpcall()

    def boom(*a, **k):
        raise socket.timeout("timed out")

    monkeypatch.setattr(mc.urllib.request, "urlopen", boom)
    monkeypatch.delenv("E3D_MCP_TIMEOUT_S", raising=False)
    assert mc.main(["--timeout", "3", "t"]) == 1
    err = capsys.readouterr().err
    assert "3 s" in err and "--timeout" in err


def test_ps1_passes_timeout_env_through_and_readme_documents_it():
    ps1 = (ROOT / "ci" / "validate-win.ps1").read_text(encoding="utf-8")
    assert "$env:E3D_MCP_TIMEOUT_S" in ps1 and "'--timeout'" in ps1
    text = (ROOT / "ci" / "README.md").read_text(encoding="utf-8")
    assert "--timeout" in text and "E3D_MCP_TIMEOUT_S" in text and "1800" in text


def test_wrapper_forwards_timeout_env_over_ssh(tmp_path, monkeypatch):
    ssh_body = 'if echo "$*" | grep -q -- "-File"; then echo "RESULT_JSON:{\\"ok\\": true}"; fi'
    monkeypatch.setenv("E3D_MCP_TIMEOUT_S", "900")
    proc, calls = _run_wrapper(tmp_path, ssh_body)
    assert proc.returncode == 0
    assert any("set E3D_MCP_TIMEOUT_S=900&& powershell" in l and "-File" in l for l in calls.splitlines())
    monkeypatch.setenv("E3D_MCP_TIMEOUT_S", "x; rm")
    proc, _ = _run_wrapper(tmp_path, ssh_body)
    assert proc.returncode == 64


def _run_wrapper_env(tmp_path, env_updates, script=None, drop=("E3D_HOST", "E3D_CI_DIR", "E3D_CI_CONFIG")):
    """Run the wrapper with fake ssh/scp and an explicit host-config environment; return (proc, calls or '')."""
    ssh, scp, log = _fake_bin(tmp_path, 'echo "RESULT_JSON:{\\"ok\\": true}"')
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.update(SSH_BIN=str(ssh), SCP_BIN=str(scp), **env_updates)
    proc = subprocess.run(["bash", str(script or ROOT / "ci" / "win-validate.sh"), "abc1234"],
                          env=env, capture_output=True, text=True, timeout=60)
    return proc, (log.read_text(encoding="utf-8") if log.exists() else "")


def test_wrapper_exits_2_without_host_config(tmp_path):
    missing = tmp_path / "missing.env"
    proc, calls = _run_wrapper_env(tmp_path, {"E3D_CI_CONFIG": str(missing)})
    assert proc.returncode == 2
    assert proc.stderr.strip() == ("win-validate: set E3D_HOST and E3D_CI_DIR "
                                   "(env or ci/local.env, see ci/local.env.example)")
    assert calls == ""  # no ssh or scp call
    # only one of the two values is not enough
    proc, calls = _run_wrapper_env(tmp_path, {"E3D_CI_CONFIG": str(missing), "E3D_HOST": "fake-host"})
    assert proc.returncode == 2 and calls == ""
    # an empty value counts as unset
    proc, calls = _run_wrapper_env(tmp_path, {"E3D_CI_CONFIG": str(missing), "E3D_HOST": "", "E3D_CI_DIR": ""})
    assert proc.returncode == 2 and calls == ""


def test_wrapper_reads_local_config_and_env_wins(tmp_path):
    marker = tmp_path / "sourced"
    cfg = tmp_path / "cfg.env"
    cfg.write_text(
        "# comment line\n\n"
        "   # indented comment\n"
        "E3D_HOST=cfg-host\r\n"
        f"E3D_CI_DIR=C:/cfg/dir $(touch {marker})\n"
        "OTHER=ignored\n",
        encoding="utf-8",
    )
    proc, calls = _run_wrapper_env(tmp_path, {"E3D_CI_CONFIG": str(cfg)})
    assert proc.returncode == 0, proc.stderr
    assert "cfg-host" in calls and "C:/cfg/dir" in calls
    assert not marker.exists()  # parsed, never sourced
    (tmp_path / "calls.log").unlink()
    # environment values win over the file; the file fills the other one
    proc, calls = _run_wrapper_env(tmp_path, {"E3D_CI_CONFIG": str(cfg), "E3D_HOST": "env-host"})
    assert proc.returncode == 0, proc.stderr
    assert "env-host" in calls and "cfg-host" not in calls
    assert "C:/cfg/dir" in calls
    (tmp_path / "calls.log").unlink()
    proc, calls = _run_wrapper_env(tmp_path, {"E3D_CI_CONFIG": str(cfg), "E3D_HOST": "env-host",
                                              "E3D_CI_DIR": "D:/env/dir"})
    assert proc.returncode == 0, proc.stderr
    assert "D:/env/dir" in calls and "C:/cfg/dir" not in calls and "cfg-host" not in calls


def test_wrapper_default_config_is_local_env_next_to_script(tmp_path):
    ci = tmp_path / "ci"
    ci.mkdir()
    for name in ("win-validate.sh", "validate-win.ps1", "mcpcall.py"):
        (ci / name).write_text((ROOT / "ci" / name).read_text(encoding="utf-8"), encoding="utf-8")
    (ci / "local.env").write_text("E3D_HOST=local-host\nE3D_CI_DIR=C:/local/dir\n", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    proc, calls = _run_wrapper_env(work, {}, script=ci / "win-validate.sh")
    assert proc.returncode == 0, proc.stderr
    assert "local-host" in calls and "C:/local/dir" in calls


def test_local_env_example_is_tracked_and_local_env_ignored():
    example = (ROOT / "ci" / "local.env.example").read_text(encoding="utf-8")
    assert "E3D_HOST=<e3d-host>" in example
    assert "E3D_CI_DIR=C:/Users/example/e3d-ci" in example
    lines = example.splitlines()
    for key in ("E3D_HOST=", "E3D_CI_DIR="):
        idx = next(i for i, l in enumerate(lines) if l.startswith(key))
        assert idx > 0 and lines[idx - 1].startswith("#")
    ignore = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "ci/local.env" in ignore
    assert not (ROOT / "ci" / "local.env").exists() or "ci/local.env" in ignore


def test_ps1_repo_dir_env_override_and_documentation_tag_probe():
    ps1 = (ROOT / "ci" / "validate-win.ps1").read_text(encoding="utf-8")
    assert "$RepoDir   = if ($env:E3D_REPO_DIR) { $env:E3D_REPO_DIR } else { Join-Path $env:USERPROFILE 'e3d-mcp' }" in ps1
    assert "opc.tcp://192.0.2.50:4840" in ps1
    assert "target_not_emulator" in ps1


def test_ci_readme_documents_config_lookup_and_repo_variables():
    text = (ROOT / "ci" / "README.md").read_text(encoding="utf-8")
    for word in ("E3D_CI_RUNNER", "E3D_HOST", "E3D_CI_DIR", "E3D_CI_CONFIG", "ci/local.env", "ci/local.env.example",
                 "win-validate.sh", "validate-win.ps1"):
        assert word in text, word
