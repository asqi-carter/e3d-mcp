"""Text-level checks of the install and start scripts for the Emulate3D host (the live run is operator-side on the box)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "agent" / "install-e3d-mcp.ps1"
START = ROOT / "agent" / "start-e3d.ps1"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _exit_table(ps1: str) -> dict:
    return {m.group(1): int(m.group(2)) for m in re.finditer(r"^\$EXIT_(\w+)\s*=\s*(\d+)\s*$", ps1, re.MULTILINE)}


def test_install_exit_code_table_and_parameters():
    ps1 = _text(INSTALL)
    assert _exit_table(ps1) == {"OK": 0, "USAGE": 1, "INSTALL": 2, "HEALTH": 3}
    for token in ["$RepoDir = (Join-Path $env:USERPROFILE 'e3d-mcp')", "[int]$Port = 8786", "[switch]$Uninstall", "[switch]$Verify"]:
        assert token in ps1, token
    assert re.search(r"Fail\s+\$EXIT_USAGE\s+\"\$RepoDir is not a git checkout", ps1)
    assert re.search(r"Fail\s+\$EXIT_HEALTH\b", ps1)


def test_install_registers_task_and_writes_launcher():
    ps1 = _text(INSTALL)
    for token in ["Register-ScheduledTask", "-TaskName $TaskName", "$TaskName = 'e3d-mcp'", "New-ScheduledTaskTrigger -AtLogOn",
                  "-LogonType Interactive", "-RestartCount", "-ExecutionTimeLimit ([TimeSpan]::Zero)", "Start-ScheduledTask",
                  "E3D_BIND=127.0.0.1", "set E3D_PORT=$Port", "run-e3d-mcp.cmd", "service.log", "%LOCALAPPDATA%",
                  "e3d-mcp.exe", "'-m', 'venv'", "'pip', 'install', '-e', '.'", "e3d_health"]:
        assert token in ps1, token


def test_install_never_clones_or_handles_credentials():
    ps1 = _text(INSTALL).lower()
    assert "git clone" not in ps1
    assert not re.search(r"'clone'", ps1)
    for word in ["get-credential", "-credential", "password"]:
        assert word not in ps1, word


def test_install_uninstall_only_removes_the_task():
    ps1 = _text(INSTALL)
    block = ps1[ps1.index("if ($Uninstall)"):ps1.index("# ---- prerequisites")]
    assert "Unregister-ScheduledTask" in block
    assert "Remove-Item" not in block
    assert "exit $EXIT_OK" in block
    assert "Remove-Item" not in ps1


def test_start_exit_code_table_and_parameters():
    ps1 = _text(START)
    assert _exit_table(ps1) == {"OK": 0, "USAGE": 1, "RUNNING": 2, "LAUNCH": 3, "IMMEDIATE": 4, "PORT": 5, "BRIDGE": 6}
    for token in ["[string]$Document", "[string]$Edition = 'Emulate3D Ultimate'", "[switch]$RestartServer", "[int]$TimeoutSec = 300"]:
        assert token in ps1, token


def test_start_has_all_steps_in_order():
    ps1 = _text(START)
    names = ["already_running", "launch", "dialogs", "immediate_window", "server_start", "port", "bridge"]
    positions = []
    for name in names:
        m = re.search(rf"^# ---- \d\. {name} ", ps1, re.MULTILINE)
        assert m, name
        positions.append(m.start())
        assert f"'{name}'" in ps1, name
    assert positions == sorted(positions)


def test_start_uses_uia_invoke_and_sendkeys_only():
    ps1 = _text(START)
    for token in ["InvokePattern", "SendWait", "StartServerAsync", "RestartServerAsync", "Accept", "RESULT_JSON:",
                  "Select Edition (2026)", "Disclaimer", "Immediate Window", "'Warning'", "textEdit", "9080",
                  "{(}{)}{ENTER}", "e3d_bridge", "e3d_status", "'ensure'", "127.0.0.1:8786"]:
        assert token in ps1, token
    for forbidden in ["SetCursorPos", "mouse_event", "SendInput"]:
        assert forbidden not in ps1, forbidden


def test_install_puts_venv_and_launcher_outside_checkout():
    ps1 = _text(INSTALL)
    assert "$LogDir   = Join-Path $env:LOCALAPPDATA 'e3d-mcp'" in ps1
    assert "$Venv     = Join-Path $LogDir 'venv'" in ps1
    assert "$RunCmd   = Join-Path $LogDir 'run-e3d-mcp.cmd'" in ps1
    assert ".venv" not in ps1
    assert not re.search(r"Join-Path \$RepoDir '(\.venv|run-e3d-mcp)", ps1)
    # the checkout is only the pip install -e . source
    assert "Push-Location $RepoDir" in ps1


def test_validate_win_default_python_follows_venv_outside_checkout_and_keeps_override():
    ps1 = _text(ROOT / "ci" / "validate-win.ps1")
    assert "E3D_CI_PYTHON" in ps1
    assert "Join-Path $env:LOCALAPPDATA 'e3d-mcp\\venv\\Scripts\\python.exe'" in ps1
    assert ".venv" not in ps1
    assert re.search(r"\$Py\s*=\s*if \(\$env:E3D_CI_PYTHON\).*elseif \(Test-Path \$VenvPy\).*else \{ 'python' \}", ps1)
    # the venv is out of reach of git clean -fdx, so no excludes for it are needed
    assert "'-e', '.venv'" not in ps1
    assert "run-e3d-mcp.cmd'" not in ps1.split("# ---- Gate 1")[1].split("# ---- Gate 2")[0].replace("%LOCALAPPDATA%\\e3d-mcp\\run-e3d-mcp.cmd", "")


def _immediate_block(ps1: str) -> str:
    return ps1[ps1.index("# ---- 4. immediate_window"):ps1.index("# ---- 5. server_start")]


def test_start_immediate_window_reuses_open_input_before_invoking_button():
    block = _immediate_block(_text(START))
    assert "$ImmediateMinWidth = 600" in block
    assert "-gt $ImmediateMinWidth" in block
    # the already-open lookup comes first, the button invoke only in the else branch
    assert block.index("-gt $ImmediateMinWidth") < block.index("Invoke-Element $button")
    assert block.index("} else {") < block.index("Invoke-Element $button")
    assert block.count("Invoke-Element $button") == 1
    # both paths report which way it went; the fallback still picks the widest new textEdit
    assert "already open, button not invoked" in block
    assert "opened via button" in block
    assert "$before.ContainsKey" in block
    assert "Sort-Object { $_.Current.BoundingRectangle.Width } -Descending" in block


def _function_block(ps1: str, name: str) -> str:
    start = re.search(rf"^function {re.escape(name)}\b(?!-)", ps1, re.MULTILINE).start()
    return ps1[start:ps1.index("\nfunction ", start + 1)]


def test_start_find_window_also_searches_child_windows():
    block = _function_block(_text(START), "Find-Window")
    assert "Get-DemoWindows" in block
    assert "TreeScope]::Children" in block
    assert "ControlType]::Window" in block
    # top-level windows are checked before the children
    assert block.index("return $w") < block.index("return $c")


def test_start_find_immediate_button_realizes_ribbon_and_retries():
    ps1 = _text(START)
    block = _function_block(ps1, "Find-ImmediateButton")
    assert "Find-ImmediateButtonOnce" in block
    assert block.count("Find-ImmediateButtonOnce") >= 2
    assert "Select-RibbonTab 'Home'" in block
    assert block.index("Select-RibbonTab $other") < block.index("Select-RibbonTab 'Home'")
    assert "SelectionItemPattern" in _function_block(ps1, "Select-RibbonTab")
    assert "InvokePattern" not in _function_block(ps1, "Select-RibbonTab")


def test_readmes_describe_scripts_order_and_pending_status():
    for readme in [ROOT / "agent" / "README.md", ROOT / "ci" / "README.md"]:
        text = _text(readme)
        for token in ["install-e3d-mcp.ps1", "start-e3d.ps1", "pending bench verification"]:
            assert token in text, (readme.name, token)
        assert text.index("install-e3d-mcp.ps1") < text.index("start-e3d.ps1")


def test_readmes_say_where_the_venv_lives_and_why():
    for readme in [ROOT / "agent" / "README.md", ROOT / "ci" / "README.md"]:
        text = _text(readme)
        assert "%LOCALAPPDATA%\\e3d-mcp\\venv" in text, readme.name
        assert "git clean -fdx" in text, readme.name
        assert "<RepoDir>\\.venv" not in text, readme.name


def test_agent_readme_documents_child_window_search_and_ribbon_realization():
    text = _text(ROOT / "agent" / "README.md")
    assert "child Window" in text
    assert "SelectionItemPattern" in text
    assert "another ribbon tab (`Arrange`, then `Visualization`, the live names), then `Home`" in text


VALIDATE = ROOT / "ci" / "validate-win.ps1"


def test_stop_helper_is_identical_in_install_and_validate_and_scoped_to_the_venv():
    blocks = []
    for path in (INSTALL, VALIDATE):
        ps1 = _text(path)
        assert len(re.findall(r"^function Stop-E3dService\b", ps1, re.MULTILINE)) == 1, path.name
        blocks.append(_function_block(ps1, "Stop-E3dService"))
    assert blocks[0] == blocks[1]
    block = blocks[0]
    for token in ["Stop-ScheduledTask", "Get-NetTCPConnection -State Listen -LocalPort $Port", "OwningProcess",
                  "'e3d-mcp\\venv'", "StartsWith($root, [StringComparison]::OrdinalIgnoreCase)", "taskkill.exe /T /F /PID"]:
        assert token in block, token
    # the path check guards the kill
    assert block.index("StartsWith($root") < block.index("taskkill.exe")
    assert "Stop-Process" not in block
    assert "Stop-E3dTask" not in _text(INSTALL)


def test_install_uses_the_helper_for_install_and_uninstall():
    ps1 = _text(INSTALL)
    uninstall = ps1[ps1.index("if ($Uninstall)"):ps1.index("# ---- prerequisites")]
    assert "Stop-E3dService $TaskName $Port" in uninstall
    assert uninstall.index("Stop-E3dService") < uninstall.index("Unregister-ScheduledTask")
    install = ps1[ps1.index("# ---- venv + pip install"):ps1.index("# ---- run-e3d-mcp.cmd")]
    assert "Stop-E3dService $TaskName $Port" in install
    assert install.index("Stop-E3dService") < install.index("'pip', 'install'")


def test_validate_gate1_stops_service_before_pip_and_gate2_uses_helper():
    ps1 = _text(VALIDATE)
    gate1 = ps1.split("# ---- Gate 1")[1].split("# ---- Gate 2")[0]
    assert "Stop-E3dService $TaskName" in gate1
    assert gate1.index("Stop-E3dService") < gate1.index("'pip', 'install', '-e', '.'")
    gate2 = ps1.split("# ---- Gate 2")[1].split("# ---- Gate 3")[0]
    assert "Stop-E3dService $TaskName" in gate2
    assert "Stop-ScheduledTask" not in gate2
    assert gate2.index("Stop-E3dService") < gate2.index("Start-ScheduledTask")


def test_install_task_user_comes_from_windows_identity():
    ps1 = _text(INSTALL)
    assert "$user      = [Security.Principal.WindowsIdentity]::GetCurrent().Name" in ps1
    # over ssh USERDOMAIN is WORKGROUP, so the env vars must not build the task user
    assert "USERDOMAIN" not in ps1.replace("over ssh USERDOMAIN is WORKGROUP", "")
    assert "$env:USERNAME" not in ps1
    assert ps1.count("-UserId $user") == 1 and "-AtLogOn -User $user" in ps1


def test_agent_readme_documents_ssh_clone_logging_console_window_and_save_prompt():
    text = _text(ROOT / "agent" / "README.md")
    for token in ["Clone over SSH", "WindowsIdentity]::GetCurrent().Name", "uvicorn logs at `warning`", "netstat", "e3d_health",
                  "8786", "console window", "have no Invoke", "answer with `n`"]:
        assert token in text, token


def test_stop_walks_parent_chain_to_venv_launcher():
    for path in (INSTALL, VALIDATE):
        block = _function_block(_text(path), "Stop-E3dService")
        assert "Win32_Process" in block, path.name
        assert "ParentProcessId" in block, path.name
        assert "$level -le 5" in block, path.name
        # cycle guard, and the venv test applies to ancestors (not only to the 8786 owner)
        assert "$seen" in block, path.name
        assert "$top = $proc" in block, path.name
        # the walk happens before the kill, and the kill targets the topmost venv ancestor's tree
        assert block.index("ParentProcessId") < block.index("taskkill.exe")
        assert "taskkill.exe /T /F /PID $top.ProcessId" in block, path.name
        assert "if ($top)" in block, path.name


def test_start_fallback_uses_live_ribbon_tabs():
    block = _function_block(_text(START), "Find-ImmediateButton")
    assert "@('Arrange', 'Visualization')" in block
    for stale in ("'View'", "'Build'", "'Tools'"):
        assert stale not in block, stale
    assert block.index("'Arrange'") < block.index("'Visualization'") < block.index("Select-RibbonTab 'Home'")


def test_start_prints_created_map_and_error_state():
    ps1 = _text(START)
    block = ps1[ps1.index("# ---- 7. bridge"):ps1.index("Finish $EXIT_OK")]
    assert "created=$created" in block
    assert "restart=$($ens.restart)" in block
    assert "$ens.created" in block
    # on error the state object is appended as JSON
    assert "state=$state" in block
    assert "$ens.state" in block and "ConvertTo-Json" in block
    assert block.index("state=$state") < block.index("created=$created")


def test_agent_readme_documents_ribbon_tabs_bridge_output_and_parent_chain_stop():
    text = _text(ROOT / "agent" / "README.md")
    for token in ["`Arrange`", "`Visualization`", "created=<json>", "restart=", "state=<json>", "ParentProcessId",
                  "Win32_Process", "taskkill /T /F /PID"]:
        assert token in text, token


def test_install_repo_dir_defaults_to_user_profile_checkout():
    ps1 = _text(INSTALL)
    assert "[string]$RepoDir = (Join-Path $env:USERPROFILE 'e3d-mcp')," in ps1


def _server_block(ps1: str) -> str:
    return ps1[ps1.index("# ---- 5. server_start"):ps1.index("# ---- 6. port")]


def test_start_foregrounds_demo3d_before_keystrokes_keyboard_only():
    ps1 = _text(START)
    for token in ["Add-Type", "user32", "SetForegroundWindow", "GetForegroundWindow", "keybd_event", "0x12",
                  "MainWindowHandle"]:
        assert token in ps1, token
    for forbidden in ["SetCursorPos", "mouse_event", "SendInput"]:
        assert forbidden not in ps1, forbidden
    helper = _function_block(ps1, "Set-DemoForeground")
    assert "keybd_event" in helper and "SetForegroundWindow" in helper and "GetForegroundWindow" in helper
    assert helper.index("keybd_event") < helper.index("SetForegroundWindow") < helper.index("GetForegroundWindow")
    assert re.search(r"-le 3|-lt 4", helper), "retries up to three times"
    block = _server_block(ps1)
    assert block.index("Set-DemoForeground") < block.index("SendWait")
    assert "Demo3D is not the foreground window; keys would go elsewhere" in block
    assert re.search(r"Stop-With \$EXIT_IMMEDIATE 'server_start' 'Demo3D is not the foreground window; keys would go elsewhere'", block)
    header = ps1[:ps1.index("Steps (one output line")]
    assert "UI Automation, SendKeys and a keyboard-only foreground call" in header
    assert "no mouse is driven" in header
    readme = _text(ROOT / "agent" / "README.md")
    for token in ["foreground", "Alt", "SetForegroundWindow", "GetForegroundWindow", "three times", "exits 4"]:
        assert token in readme, token


def test_start_rechecks_keyboard_focus_after_setfocus():
    block = _server_block(_text(START))
    focus = block.index("SetFocus()")
    check = block.index("HasKeyboardFocus", focus)
    assert focus < check < block.index("SendWait")
    again = block.index("Set-DemoForeground", check)
    assert check < again < block.index("SendWait")
    assert block.count("SetFocus()") >= 2


def test_start_confirms_echo_in_output_pane_and_retries_once():
    ps1 = _text(START)
    assert "textOutput" in ps1 and "TextPattern" in ps1
    block = _server_block(ps1)
    assert block.index("SendWait") < block.index("Get-OutputText", block.index("SendWait"))
    assert "landed on attempt" in block
    assert re.search(r"-le 2|-lt 3", block), "at most one repeat"
    assert block.index("Find-Window 'Warning'") < block.index("landed on attempt")
    pane = _function_block(ps1, "Get-OutputText")
    assert "textOutput" in pane and "TextPattern" in pane and "DocumentRange" in pane
