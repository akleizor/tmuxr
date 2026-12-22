"""GH-957: a server id is joined to the state root with `Path /`, so an absolute or
traversal id aimed `server remove` straight at rmtree outside the state root. The
guard: validate the id at register, re-check containment at remove.
"""
import json
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import cli
import runtime


def make_config(tmp_path, servers, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setenv("TMUXR_HOME", str(state))
    (state / "servers").mkdir(parents=True, exist_ok=True)
    (state / "config.json").write_text(json.dumps({"schemaVersion": 1, "servers": servers}))
    return state


def plant_escape_target(tmp_path):
    """A directory outside the state root with contents whose permissions a
    _remove_bundle chmod sweep would destroy."""
    plant = tmp_path / "outside-target"
    inner = plant / "inner"
    inner.mkdir(parents=True)
    (inner / "keep.txt").write_text("precious")
    (inner / "keep.txt").chmod(0o444)
    inner.chmod(0o555)
    plant.chmod(0o755)
    return plant


def assert_plant_intact(plant):
    assert plant.is_dir()
    inner = plant / "inner"
    assert inner.is_dir()
    assert (inner / "keep.txt").read_text() == "precious"
    assert stat.S_IMODE(inner.stat().st_mode) == 0o555
    assert stat.S_IMODE((inner / "keep.txt").stat().st_mode) == 0o444


@pytest.mark.parametrize("bad_id", [
    "/tmp/x", "a/../../b", "..", "x/..", "",
    "./work", "work/",  # Path normalizes these away; the raw text still carries a '/'
])
def test_register_refuses_ids_that_are_not_one_path_component(bad_id, tmp_path, monkeypatch, capsys):
    make_config(tmp_path, [], monkeypatch)
    assert cli.main(["server", "enable", bad_id]) == cli.EXIT_USAGE
    err = capsys.readouterr().err
    assert "one path component" in err
    config = json.loads((tmp_path / "state" / "config.json").read_text())
    assert config["servers"] == []


def test_register_accepts_one_component_id(tmp_path, monkeypatch):
    make_config(tmp_path, [], monkeypatch)
    assert cli.main(["server", "enable", "work"]) == 0
    config = json.loads((tmp_path / "state" / "config.json").read_text())
    assert [s["id"] for s in config["servers"]] == ["work"]


@pytest.mark.parametrize("escaping_id", ["../../outside-target", None])
def test_remove_refuses_id_escaping_state_root_and_touches_nothing(
    escaping_id, tmp_path, monkeypatch, capsys
):
    plant = plant_escape_target(tmp_path)
    bad_id = escaping_id or str(plant)
    state = make_config(tmp_path, [{
        "id": bad_id, "socketMode": "label", "socketValue": "default",
        "autoRestore": False, "maxBundleAgeSeconds": 172800,
    }], monkeypatch)
    monkeypatch.setattr(cli, "server_alive", lambda server: False)
    try:
        assert cli.main(["server", "remove", bad_id]) == cli.EXIT_USAGE
        err = capsys.readouterr().err
        assert "escapes" in err
        assert_plant_intact(plant)
    finally:
        for path in (plant / "inner", plant):
            if path.is_dir():
                path.chmod(0o755)
    config = json.loads((state / "config.json").read_text())
    assert [s["id"] for s in config["servers"]] == [bad_id]


def test_remove_refuses_escaping_id_whose_target_is_missing(tmp_path, monkeypatch, capsys):
    escaping_id = "../outside-missing"
    state = make_config(tmp_path, [{
        "id": escaping_id, "socketMode": "label", "socketValue": "default",
        "autoRestore": False, "maxBundleAgeSeconds": 172800,
    }], monkeypatch)
    monkeypatch.setattr(cli, "server_alive", lambda server: False)
    assert cli.main(["server", "remove", escaping_id]) == cli.EXIT_USAGE
    assert "escapes" in capsys.readouterr().err
    config = json.loads((state / "config.json").read_text())
    assert [s["id"] for s in config["servers"]] == [escaping_id]


def test_remove_refuses_escaping_id_behind_a_symlink_and_touches_nothing(
    tmp_path, monkeypatch, capsys
):
    plant = plant_escape_target(tmp_path)
    state = make_config(tmp_path, [{
        "id": "work", "socketMode": "label", "socketValue": "default",
        "autoRestore": False, "maxBundleAgeSeconds": 172800,
    }], monkeypatch)
    (state / "servers" / "work").symlink_to(plant)
    monkeypatch.setattr(cli, "server_alive", lambda server: False)
    try:
        assert cli.main(["server", "remove", "work"]) == cli.EXIT_USAGE
        assert "escapes" in capsys.readouterr().err
        assert_plant_intact(plant)
    finally:
        for path in (plant / "inner", plant):
            if path.is_dir():
                path.chmod(0o755)
    assert (state / "servers" / "work").is_symlink()
    config = json.loads((state / "config.json").read_text())
    assert [s["id"] for s in config["servers"]] == ["work"]


def test_remove_still_deletes_contained_server_root(tmp_path, monkeypatch):
    state = make_config(tmp_path, [{
        "id": "work", "socketMode": "label", "socketValue": "default",
        "autoRestore": False, "maxBundleAgeSeconds": 172800,
    }], monkeypatch)
    bundle = state / "servers" / "work"
    bundle.mkdir(parents=True)
    (bundle / "current").write_text("x")
    monkeypatch.setattr(cli, "server_alive", lambda server: False)
    assert cli.main(["server", "remove", "work"]) == 0
    assert not bundle.exists()
    config = json.loads((state / "config.json").read_text())
    assert config["servers"] == []


@pytest.mark.parametrize("operation", ["restore", "wait_ready", "attach"])
def test_server_record_rejects_invalid_id_before_probing_tmux(operation, tmp_path, monkeypatch):
    server_id = "../invalid"
    record = {"id": server_id}
    make_config(tmp_path, [record], monkeypatch)
    monkeypatch.setattr(cli, "server_alive", lambda server: pytest.fail("unexpected tmux probe"))
    kwargs = {} if operation == "restore" else {"timeout": 0}
    with pytest.raises(cli.ContractError, match="one path component"):
        getattr(cli, operation)({"servers": [record]}, server_id, **kwargs)


def plant_timestamp_bundle(plant):
    """A timestamp-named bundle whose name prune_bundles' pattern matches, so a
    prune reaching this directory would delete it."""
    bundle = plant / "20261202T120000Z-deadbeef"
    bundle.mkdir()
    (bundle / "layout.txt").write_text("precious layout")
    (bundle / "layout.txt").chmod(0o444)
    bundle.chmod(0o555)
    return bundle


def unchmod_plant(*dirs):
    for path in dirs:
        if path.is_dir():
            path.chmod(0o755)


@pytest.mark.parametrize("escaping_id", [
    "../../x", "/tmp/x", "",
    "./work", "work/",  # Path normalizes these away; the raw text still carries a '/'
])
def test_server_root_itself_refuses_ids_that_are_not_one_path_component(escaping_id, tmp_path, monkeypatch):
    make_config(tmp_path, [], monkeypatch)
    with pytest.raises(cli.ContractError, match="one path component"):
        cli.server_root(escaping_id)


def test_server_root_still_joins_a_one_component_id(tmp_path, monkeypatch):
    state = make_config(tmp_path, [], monkeypatch)
    assert cli.server_root("work") == state / "servers" / "work"


@pytest.mark.parametrize("escaping_id", ["../../outside-target", None])
def test_prune_refuses_id_escaping_state_root_and_touches_nothing(
    escaping_id, tmp_path, monkeypatch
):
    plant = plant_escape_target(tmp_path)
    bundle = plant_timestamp_bundle(plant)
    make_config(tmp_path, [], monkeypatch)
    bad_id = escaping_id or str(plant)
    try:
        with pytest.raises(cli.ContractError, match="one path component"):
            cli.prune_bundles(bad_id, set())
        assert_plant_intact(plant)
        assert (bundle / "layout.txt").read_text() == "precious layout"
        assert stat.S_IMODE(bundle.stat().st_mode) == 0o555
        assert stat.S_IMODE((bundle / "layout.txt").stat().st_mode) == 0o444
    finally:
        unchmod_plant(bundle, plant / "inner", plant)


@pytest.mark.parametrize("escaping_id", ["../../outside-target", None])
@pytest.mark.parametrize("sessions", ["main: 1 windows\n", ""])
def test_save_refuses_config_id_escaping_state_root_and_touches_nothing(
    escaping_id, sessions, tmp_path, monkeypatch, capsys
):
    plant = plant_escape_target(tmp_path)
    bundle = plant_timestamp_bundle(plant)
    escaping_id = escaping_id or str(plant)
    state = make_config(tmp_path, [{
        "id": escaping_id, "socketMode": "label", "socketValue": "default",
        "autoRestore": False, "maxBundleAgeSeconds": 172800,
    }], monkeypatch)
    alive_calls = []
    tmux_calls = []
    option_writes = []
    config_path = state / "config.json"
    original_config = config_path.read_bytes()

    def fake_alive(server):
        alive_calls.append(server)
        return True

    def fake_tmux(server, *args, **kwargs):
        tmux_calls.append(args)
        if args[0] == "set-option":
            option_writes.append(args)
        return subprocess.CompletedProcess(
            args, 0, sessions if args[0] == "list-sessions" else "")

    monkeypatch.setattr(cli, "server_alive", fake_alive)
    monkeypatch.setattr(cli, "tmux", fake_tmux)
    monkeypatch.setattr(runtime, "run", lambda *args, **kwargs: pytest.fail("unexpected subprocess"))
    try:
        assert cli.main(["save", "--server", escaping_id]) == cli.EXIT_USAGE
        err = capsys.readouterr().err
        assert "configuration error" in err
        assert "one path component" in err
        assert alive_calls == []
        assert tmux_calls == []
        # "touches nothing" covers the live server too: a refused save must not
        # even set tmux options for the escape-named server, with or without
        # sessions (pre-fix: three set-option writes, then exit 0 when empty).
        assert option_writes == []
        assert_plant_intact(plant)
        assert (bundle / "layout.txt").read_text() == "precious layout"
        assert stat.S_IMODE(bundle.stat().st_mode) == 0o555
        assert stat.S_IMODE((bundle / "layout.txt").stat().st_mode) == 0o444
        # The save path joins the id before prune, too: the lock file must not
        # land next to the plant either.
        assert not (tmp_path / "outside-target.lock").exists()
        assert not (state / "locks").exists()
        assert not (state / "work").exists()
        assert config_path.read_bytes() == original_config
        config = json.loads(config_path.read_text())
        assert [s["id"] for s in config["servers"]] == [escaping_id]
    finally:
        unchmod_plant(bundle, plant / "inner", plant)
        for stray in tmp_path.glob("outside-target.*"):
            if stray.is_dir():
                unchmod_plant(stray)
                shutil.rmtree(stray)
