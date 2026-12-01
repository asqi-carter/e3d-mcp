"""Text-level checks of the e3d-agent files (the live run is operator-side on the Emulate3D host)."""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
AGENT = ROOT / "agent"


def _ps1() -> str:
    return (AGENT / "e3d-agent.ps1").read_text(encoding="utf-8")


def test_agent_ps1_contains_exit_code_table():
    ps1 = _ps1()
    for name, code in [("EXIT_OK", 0), ("EXIT_USAGE", 1), ("EXIT_LOCK", 2), ("EXIT_TIMEOUT", 3), ("EXIT_ACCOUNTING", 4)]:
        assert re.search(rf"\${name}\s*=\s*{code}\b", ps1), name
    assert "exit $exitCode" in ps1
    # A timeout must be mapped to the timeout code, never left at 0.
    assert re.search(r"\$exitCode\s*=\s*\$EXIT_TIMEOUT", ps1)


def test_agent_ps1_contains_watchdog_timer():
    ps1 = _ps1()
    assert "System.Timers.Timer" in ps1
    assert "Register-ObjectEvent" in ps1
    assert "Elapsed" in ps1
    assert "Wait-Event" in ps1
    assert not re.search(r"\.ReadLine\(", ps1)  # no blocking read loop


def test_agent_ps1_has_no_dash_p_prompt_argv():
    ps1 = _ps1()
    assert not re.search(r"-p\s+\"?\$Prompt", ps1, re.IGNORECASE)
    assert "StandardInput" in ps1  # the prompt is delivered on stdin


def test_agent_ps1_state_flags_and_defaults():
    ps1 = _ps1()
    for token in [".e3d-agent", ".sid", ".sid.history", ".lock", ".stream.jsonl", "started_at",
                  "[switch]$Check", "[switch]$Echo", "[switch]$Batch", "[switch]$New",
                  "$Model = 'claude-opus-5-5'", "'mcp__e3d-mcp Read Grep Glob'", "mcp__logix-mcp",
                  "echoctl --status", "e3d_health", "e3d_bridge", "Responding", "ITEM", "ACCOUNTING:"]:
        assert token in ps1, token


def test_mcp_json_registers_e3d_mcp():
    doc = json.loads((AGENT / "mcp.json").read_text(encoding="utf-8"))
    assert doc["mcpServers"]["e3d-mcp"]["url"] == "http://127.0.0.1:8786/mcp"
    assert "logix-mcp" in doc["mcpServers"]


def test_installer_and_readme_exist():
    inst = (AGENT / "install-e3d-agent.ps1").read_text(encoding="utf-8")
    assert "e3d-agent.ps1" in inst and "mcp.json" in inst
    readme = (AGENT / "README.md").read_text(encoding="utf-8")
    assert "pending bench verification" in readme.lower()
