import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def test_package_sources_have_no_machine_specific_user_or_homebrew_path():
    files = [ROOT / "src/recovery.py", ROOT / "src/cli.py",
             ROOT / "README.md", ROOT / "references/operations.md"]
    raw = "\n".join(p.read_text() for p in files)
    assert "/Users/alex" not in raw
    assert "/opt/homebrew" not in raw
    assert "claude-opus" not in raw
    assert "llmgate" not in raw
    assert "helix" not in raw


def test_top_level_help_describes_service_reconcile():
    env = os.environ.copy()
    env["COLUMNS"] = "80"
    env["PYTHON_COLORS"] = "0"
    env.pop("XPC_SERVICE_NAME", None)
    result = subprocess.run(
        [sys.executable, str(ROOT / "bin/tmuxr"), "--help"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert "==SUPPRESS==" not in result.stdout
    rows = [" ".join(line.split()) for line in result.stdout.splitlines()]
    described = [
        row for row in rows
        if row == "service-reconcile check and recover sessions (launchd only)"
    ]
    assert len(described) == 1, result.stdout


