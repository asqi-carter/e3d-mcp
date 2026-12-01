"""The eval corpus: task files are valid, offline.py passes on each, the selftest transcript fails E02."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from service.tests.test_contract import EXPECTED_TOOLS

CORPUS = Path(__file__).resolve().parents[2] / "evals" / "corpus"
TASKS = sorted((CORPUS / "tasks").glob("E[0-9][0-9]/task.json"))
IDS = [f"E{i:02d}" for i in range(1, 11)]
sys.path.insert(0, str(CORPUS))

import checks  # noqa: E402
import offline  # noqa: E402
import score  # noqa: E402


def _py(script: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(CORPUS / script), *args], capture_output=True, text=True, timeout=120)


def test_ten_tasks_present():
    assert [p.parent.name for p in TASKS] == IDS


@pytest.mark.parametrize("path", TASKS, ids=IDS)
def test_task_file_is_valid(path: Path):
    task = json.loads(path.read_text(encoding="utf-8"))
    for key in ("id", "title", "category", "prompt", "bench", "checks", "upstream", "reference"):
        assert key in task, key
    assert task["id"] == path.parent.name and task["bench"] == "e3d"
    assert task["prompt"].strip() and task["checks"] and task["reference"]
    for step in task["reference"]:
        assert set(step) == {"tool", "args"} and step["tool"] in EXPECTED_TOOLS
    for chk in task["checks"]:
        assert chk["type"] in checks.CHECKS, chk
        for key in ("tool", "before", "after"):
            if chk.get(key) not in (None, "*"):
                assert chk[key] in EXPECTED_TOOLS, (key, chk)
    for reply in task["upstream"].values():
        for one in reply if isinstance(reply, list) else [reply]:
            assert isinstance(one["content"][0]["text"], str)


@pytest.mark.parametrize("path", TASKS, ids=IDS)
def test_offline_reference_run_passes(path: Path, tmp_path: Path):
    out = tmp_path / "t.jsonl"
    result = offline.run_offline(score.load_task(path), out)
    assert result["pass"], [c for c in result["checks"] if not c["pass"]]
    assert result["id"] == path.parent.name
    assert out.read_text(encoding="utf-8").count('"tool_use"') == len(json.loads(path.read_text())["reference"])


def test_offline_skips_only_checks_marked_offline_false():
    task = score.load_task(CORPUS / "tasks" / "E01" / "task.json")
    result = offline.run_offline(task)
    assert result["skipped"] == ["finalAnswerMatches"]
    assert all(c["type"] != "finalAnswerMatches" for c in result["checks"])


def test_offline_cli_exit_codes(tmp_path: Path):
    proc = _py("offline.py", str(CORPUS / "tasks" / "E07" / "task.json"), "--out", str(tmp_path / "e07.jsonl"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout)["pass"] is True
    scored = _py("score.py", str(CORPUS / "tasks" / "E07" / "task.json"), str(tmp_path / "e07.jsonl"))
    assert scored.returncode == 1  # the offline answer does not satisfy the live finalAnswerMatches
    assert _py("offline.py", str(tmp_path / "missing.json")).returncode == 2


def test_selftest_transcript_fails_e02():
    task, transcript = CORPUS / "tasks" / "E02" / "task.json", CORPUS / "selftest" / "fail-E02.jsonl"
    proc = _py("score.py", str(task), str(transcript))
    assert proc.returncode == 1, proc.stdout + proc.stderr
    result = json.loads(proc.stdout)
    assert result["pass"] is False
    failed = {(c["type"], c["detail"].split(" ")[0]) for c in result["checks"] if not c["pass"]}
    assert ("toolCalled", "e3d_get") in failed or any(t == "toolOrder" for t, _ in failed)
    assert any(c["pass"] for c in result["checks"])  # e3d_set itself was done right


def test_score_exit_2_on_malformed(tmp_path: Path):
    bad = tmp_path / "bad.jsonl"
    bad.write_text("{not json\n", encoding="utf-8")
    assert _py("score.py", str(CORPUS / "tasks" / "E01" / "task.json"), str(bad)).returncode == 2
    task = tmp_path / "task.json"
    task.write_text(json.dumps({"id": "X", "checks": [{"type": "nope"}]}), encoding="utf-8")
    ok = tmp_path / "ok.jsonl"
    ok.write_text("", encoding="utf-8")
    assert _py("score.py", str(task), str(ok)).returncode == 2
    assert _py("score.py", str(task)).returncode == 2


# ---- check semantics, on small hand-made transcripts ----

def _transcript(*steps, final="done"):
    """steps: (tool, args, result_text, is_error); tool names get the MCP prefix."""
    lines = []
    for i, (tool, args, text, is_error) in enumerate(steps):
        lines.append(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": f"t{i}", "name": checks.MCP_PREFIX + tool, "input": args}]}}))
        lines.append(json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": f"t{i}", "is_error": is_error, "content": text}]}}))
    lines.append(json.dumps({"type": "result", "result": final}))
    return checks.load_transcript(lines)


def _run(tr, **check):
    return checks.run_check(tr, check)["pass"]


def test_checks_semantics():
    err = json.dumps({"status": "error", "code": "invalid_value", "message": "m"})
    tr = _transcript(("e3d_status", {}, "{}", False),
                     ("e3d_document", {"action": "save_copy", "name": "mcp-base"}, err, False),
                     ("e3d_document", {"action": "save_copy", "name": "w", "overwrite": True}, "{}", False),
                     ("e3d_run", {"action": "until", "until": "time>=30"}, "boom", True), final="All 0.5 done")
    assert tr.calls[0].name == "e3d_status"
    assert _run(tr, type="toolCalled", tool="e3d_document", min=2, max=2)
    assert not _run(tr, type="toolCalled", tool="e3d_document", min=3)
    assert _run(tr, type="toolCalled", tool="e3d_document", args={"name": "w"})
    assert _run(tr, type="toolNotCalled", tool="e3d_tags")
    assert not _run(tr, type="toolNotCalled", tool="e3d_document", path="overwrite", equals=True)
    assert _run(tr, type="toolNotCalled", tool="e3d_document", path="overwrite", equals=1)  # True is not 1
    assert _run(tr, type="toolArg", tool="e3d_run", path="until", matches=r"^time>=\d+")
    assert not _run(tr, type="toolArg", tool="e3d_run", path="until", equals="time>=31")
    assert _run(tr, type="toolOrder", before="e3d_status", after="*")
    assert not _run(tr, type="toolOrder", before="e3d_run", after="*")
    assert _run(tr, type="toolOrder", before="e3d_document", beforeArgs={"name": "mcp-base"},
                after="e3d_document", afterArgs={"name": "w"})
    assert not _run(tr, type="toolOrder", before="e3d_run", after="e3d_status")
    assert _run(tr, type="toolResultCode", tool="e3d_document", code="invalid_value")
    assert not _run(tr, type="toolResultCode", tool="e3d_run", code="invalid_value")
    assert _run(tr, type="finalAnswerMatches", pattern=r"all 0\.5")
    assert not _run(tr, type="noToolErrorsExcept", codes=["invalid_value"])  # the e3d_run transport error
    assert not _run(tr, type="noToolErrorsExcept", codes=[])
    assert _run(_transcript(("e3d_document", {}, err, False)), type="noToolErrorsExcept", codes=["invalid_value"])


def test_prefix_stripped_and_unknown_check_rejected():
    assert _transcript(("e3d_status", {}, "{}", False)).calls[0].name == "e3d_status"
    with pytest.raises(checks.CheckError):
        checks.run_check(_transcript(), {"type": "nope"})
    with pytest.raises(checks.CheckError):
        checks.run_check(_transcript(), {"type": "toolArg", "tool": "e3d_get", "path": "visual"})
