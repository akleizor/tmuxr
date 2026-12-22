import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
REGISTER = ROOT / "hooks" / "tmuxc-register.sh"
RELEASE = ROOT / "hooks" / "tmuxc-release.sh"


def test_register_and_release_track_session_file(tmp_path):
    env = os.environ | {"HOME": str(tmp_path), "TMUXR_HOME": str(tmp_path / "state"), "TMUX_PANE": ""}
    payload = json.dumps({
        "session_id": "11111111-1111-4111-8111-111111111111",
        "cwd": "/repo",
        "hook_event_name": "SessionStart",
    })
    done = subprocess.run(["bash", str(REGISTER)], input=payload, capture_output=True, text=True, env=env)
    assert done.returncode == 0, done.stderr
    tracked = list((tmp_path / "state/active").glob("claude-*.json"))
    assert len(tracked) == 1
    record = json.loads(tracked[0].read_text())
    assert record["session_id"] == "11111111-1111-4111-8111-111111111111"
    assert record["pid"] == record["ppid"]


@pytest.mark.parametrize("parent_name, intermediates", [
    pytest.param("claude", 0, id="direct-claude"),
    pytest.param("claude", 4, id="fifth-ancestor"),
    pytest.param("not-claude", 0, id="caller-pid-fallback"),
])
def test_register_preserves_tracker_pid(tmp_path, parent_name, intermediates):
    ancestor = tmp_path / parent_name
    ancestor.symlink_to(shutil.which("bash") or "/bin/bash")
    env = os.environ | {"HOME": str(tmp_path), "TMUXR_HOME": str(tmp_path / "state"), "TMUX_PANE": ""}
    payload = json.dumps({"session_id": "22222222-1111-4111-8111-111111111111", "cwd": "/repo"})
    launch = f"bash {shlex.quote(str(REGISTER))}"
    for _ in range(intermediates):
        launch = f"bash -c {shlex.quote(launch + '; exit $?')}"
    script = f'echo $$ > {shlex.quote(str(tmp_path / "pid"))}; {launch}; exit $?'
    done = subprocess.run(["bash", "-c", '"$1" -c "$2"', "launch-tracker", str(ancestor), script],
                          input=payload, capture_output=True, text=True, env=env)
    assert done.returncode == 0, done.stderr
    pid = (tmp_path / "pid").read_text().strip()
    tracked = list((tmp_path / "state/active").glob("claude-*.json"))
    assert [p.name for p in tracked] == [f"claude-{pid}.json"]
    assert str(json.loads(tracked[0].read_text())["ppid"]) == pid


def test_register_fails_on_malformed_input_and_skips_bridge_env(tmp_path):
    env = os.environ | {"HOME": str(tmp_path), "TMUXR_HOME": str(tmp_path / "state"), "TMUX_PANE": ""}
    bad = subprocess.run(["bash", str(REGISTER)], input="{", capture_output=True, text=True, env=env)
    assert bad.returncode != 0
    assert not list((tmp_path / "state/active").glob("claude-*.json"))

    bridge = subprocess.run(["bash", str(REGISTER)], input="{}", capture_output=True, text=True,
                            env=env | {"CLAUDE_CODE_ENVIRONMENT_KIND": "bridge"})
    assert bridge.returncode == 0 and bridge.stdout == ""
    assert not list((tmp_path / "state/active").glob("claude-*.json"))
