import json
import os
import plistlib
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import assistants
import recovery

CLAUDE_ID = "11111111-1111-4111-8111-111111111111"
CODEX_ID = "22222222-2222-4222-8222-222222222222"
PI_ID = "33333333-3333-4333-8333-333333333333"


def test_default_config_is_native_and_generic(tmp_path):
    cfg = recovery.default_config(tmp_path)
    assert cfg["claudeLauncher"] == "native"
    assert cfg["intervalSeconds"] == 300
    assert cfg["servers"] == [{
        "id": "default", "socketMode": "label", "socketValue": "default",
        "autoRestore": True, "maxBundleAgeSeconds": 172800,
    }]
    raw = json.dumps(cfg)
    assert "ccmorphSource" not in cfg
    assert "/opt/homebrew" not in raw


def test_launcher_argv_native_and_ccmorph(tmp_path):
    claude = {"provider": "claude", "providerSessionId": "abc",
              "launcherAdapter": "native", "launcherState": {}}
    codex = {"provider": "codex", "providerSessionId": "xyz",
             "launcherAdapter": "native", "launcherState": {}}
    assert recovery.launch_command(claude, {}) == "TMUX= command claude --resume abc"
    assert recovery.launch_command(codex, {}) == "TMUX= command codex resume xyz"
    pi = {"provider": "pi", "providerSessionId": "pi-id",
          "launcherAdapter": "native", "launcherState": {}}
    assert recovery.launch_command(pi, {}) == "TMUX= command pi --session pi-id"
    cc = {**claude, "launcherAdapter": "ccmorph", "launcherState": {"profile": "team-a"}}
    executable = tmp_path / "ccmorph"
    executable.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
    executable.chmod(0o755)
    cmd = recovery.launch_command(cc, {})
    result = subprocess.run(["bash", "-c", cmd], check=True, text=True, capture_output=True,
                            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"})
    assert result.stdout.splitlines() == ["run", "team-a", "--resume", "abc"]
    assert "eval" not in cmd
    assert "command claude --resume" not in cmd  # no silent wrong-profile fallback


def test_sandbox_launcher_wraps_every_agent_with_empty_tmux(tmp_path):
    sandbox = tmp_path / "sandbox.py"
    sandbox.write_text("import os, sys\nprint(repr(os.environ.get('TMUX')), *sys.argv[1:])\n")
    for name in ("claude", "pi", "ccmorph"):
        exe = tmp_path / name
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
    config = {"sandboxLauncher": str(sandbox)}
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "TMUX": "/tmp/sock,1,0"}
    cases = [
        ({"provider": "claude", "providerSessionId": "abc", "launcherAdapter": "native"},
         f"'' -- {tmp_path}/claude --resume abc"),
        ({"provider": "pi", "providerSessionId": "p1", "launcherAdapter": "native"},
         f"'' -- {tmp_path}/pi --session p1"),
        ({"provider": "claude", "providerSessionId": "abc", "launcherAdapter": "ccmorph",
          "launcherState": {"profile": "oli"}},
         f"'' -- {tmp_path}/ccmorph run oli --resume abc"),
    ]
    shadow = "pi() { echo function; }; claude() { echo function; }; ccmorph() { echo function; }; "
    for agent, expected in cases:
        cmd = recovery.launch_command(agent, config)
        for shell in (["zsh", "-f", "-c"], ["bash", "--norc", "-c"]):
            out = subprocess.run([*shell, shadow + cmd], check=True, text=True,
                                 capture_output=True, env=env)
            assert out.stdout.strip() == expected, shell


def test_launchd_plist_has_no_shell_or_secrets(tmp_path):
    payload = recovery.launchd_plist(
        "/usr/bin/python3", "/pkg/bin/tmuxr", 300, tmp_path / "stdout.log",
        search_path="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
    )
    p = plistlib.loads(payload)
    assert p["ProgramArguments"] == ["/usr/bin/python3", "/pkg/bin/tmuxr", "service-reconcile"]
    assert p["RunAtLoad"] is True
    assert p["StartInterval"] == 300
    assert p["EnvironmentVariables"]["PATH"] == "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    assert "KeepAlive" not in p
    assert p["ProcessType"] == "Interactive"  # the restored tmux server inherits it
    assert "/bin/sh" not in json.dumps(p)
    assert "KEY" not in json.dumps(p)


@pytest.mark.parametrize("simple", [True, False], ids=["hookless", "tracked"])
def test_a_hookless_claude_never_blocks_a_snapshot(monkeypatch, simple):
    def ps(argv, **kwargs):
        assert argv[0] == "ps" and argv[-1] == "42"
        return subprocess.CompletedProcess(argv, 0, "claude CLAUDE_CODE_SIMPLE=1" if simple else "claude")

    monkeypatch.setattr(subprocess, "run", ps)
    tree = {"1": [("42", "claude", "Thu Dec 10 01:08:19 2026")]}
    pane = {"pane_pid": "1", "coordinate": "work:1.1"}
    if simple:
        assert assistants.resolve(pane, tree, {}, [], {}) is None
    else:
        with pytest.raises(assistants.RecoveryError, match="lacks a session ID"):
            assistants.resolve(pane, tree, {}, [], {})
