import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).parents[1]
WATCHDOG = ROOT / "bin/tmuxr-watchdog"


def fixture(tmp_path, doctor_exit):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tmuxr = bin_dir / "tmuxr"
    tmuxr.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' 'FAIL capture:default age=999s max=600s'\nexit {doctor_exit}\n"
    )
    tmuxr.chmod(0o755)
    notifier = bin_dir / "notifier"
    notifier.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$NOTIFY_LOG\"\n")
    notifier.chmod(0o755)
    tmux = bin_dir / "tmux"
    tmux.write_text(
        "#!/bin/sh\n"
        "[ \"$1\" = list-sessions ] && exit 0\n"
        "printf '%s\\n' \"$*\" >> \"$TMUX_LOG\"\n"
    )
    tmux.chmod(0o755)
    env = os.environ | {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "TMUXR_BIN": str(tmuxr),
        "TMUXR_NOTIFIER": str(notifier),
        "TMUXR_WATCHDOG_STATE": str(tmp_path / "state/failed"),
        "NOTIFY_LOG": str(tmp_path / "notify.log"),
        "TMUX_LOG": str(tmp_path / "tmux.log"),
    }
    return env


def notified(tmp_path):
    path = tmp_path / "notify.log"
    return len(path.read_text().splitlines()) if path.exists() else 0


def set_doctor(env, text):
    Path(env["TMUXR_BIN"]).write_text(f"#!/bin/sh\n{text}\n")
    Path(env["TMUXR_BIN"]).chmod(0o755)


def test_sustained_failure_alerts_once_until_recovery(tmp_path):
    env = fixture(tmp_path, 1)
    first = subprocess.run([WATCHDOG], env=env, text=True, capture_output=True)
    second = subprocess.run([WATCHDOG], env=env, text=True, capture_output=True)
    third = subprocess.run([WATCHDOG], env=env, text=True, capture_output=True)
    assert first.returncode == second.returncode == third.returncode == 1
    # First failing check arms the incident; only the sustained second alerts.
    assert first.stderr == ""
    assert "tmuxr recovery unhealthy" in second.stderr
    assert third.stderr == ""
    assert notified(tmp_path) == 1
    assert len((tmp_path / "tmux.log").read_text().splitlines()) == 1

    set_doctor(env, "exit 0")
    subprocess.run([WATCHDOG], env=env, check=True)
    assert not Path(env["TMUXR_WATCHDOG_STATE"]).exists()

    # Recovery closed the incident: a new failure needs two checks to re-alert.
    set_doctor(env, "printf '%s\\n' 'FAIL capture:default age=999s max=600s'\nexit 1")
    subprocess.run([WATCHDOG], env=env, capture_output=True)
    assert notified(tmp_path) == 1
    subprocess.run([WATCHDOG], env=env, capture_output=True)
    assert notified(tmp_path) == 2


def test_single_blip_never_alerts(tmp_path):
    env = fixture(tmp_path, 1)
    subprocess.run([WATCHDOG], env=env, capture_output=True)
    set_doctor(env, "exit 0")
    subprocess.run([WATCHDOG], env=env, check=True)
    set_doctor(env, "printf '%s\\n' 'FAIL service:launchd last exit code 1'\nexit 1")
    subprocess.run([WATCHDOG], env=env, capture_output=True)
    set_doctor(env, "exit 0")
    subprocess.run([WATCHDOG], env=env, check=True)
    assert notified(tmp_path) == 0
    assert not Path(env["TMUXR_WATCHDOG_STATE"]).exists()


def test_volatile_detail_does_not_realert(tmp_path):
    # age=NNNs changes every check; it must not create a new incident each time.
    env = fixture(tmp_path, 1)
    set_doctor(env, "printf '%s\\n' 'FAIL capture:default age=100s max=600s'\nexit 1")
    subprocess.run([WATCHDOG], env=env, capture_output=True)
    set_doctor(env, "printf '%s\\n' 'FAIL capture:default age=700s max=600s'\nexit 1")
    subprocess.run([WATCHDOG], env=env, capture_output=True)
    set_doctor(env, "printf '%s\\n' 'FAIL capture:default age=1234s max=600s'\nexit 1")
    subprocess.run([WATCHDOG], env=env, capture_output=True)
    assert notified(tmp_path) == 1


def test_new_failure_class_needs_two_checks(tmp_path):
    env = fixture(tmp_path, 1)
    subprocess.run([WATCHDOG], env=env, capture_output=True)
    subprocess.run([WATCHDOG], env=env, capture_output=True)
    assert notified(tmp_path) == 1
    set_doctor(env, "printf '%s\\n' 'FAIL service:launchd not loaded'\nexit 1")
    subprocess.run([WATCHDOG], env=env, capture_output=True)
    assert notified(tmp_path) == 1
    subprocess.run([WATCHDOG], env=env, capture_output=True)
    assert notified(tmp_path) == 2


def test_legacy_bare_hex_state_transitions(tmp_path):
    env = fixture(tmp_path, 1)
    state = Path(env["TMUXR_WATCHDOG_STATE"])
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text("0" * 64)  # old generation wrote a bare fingerprint
    subprocess.run([WATCHDOG], env=env, capture_output=True)
    assert notified(tmp_path) == 0
    fingerprint, count = state.read_text().split()
    assert count == "1"
    assert fingerprint != "0" * 64
    subprocess.run([WATCHDOG], env=env, capture_output=True)
    assert notified(tmp_path) == 1
