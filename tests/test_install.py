"""Exercise the standalone package in a disposable home and a private tmux socket."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import pytest

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import cli
import assistants
import recovery
import runtime


@pytest.fixture
def home(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(('TMUX', 'CLAUDE_', 'XPC_', 'CODEX_', 'HERMES_')):
            monkeypatch.delenv(key)
    for key, value in dict(HOME=str(tmp_path), TMUXR_HOME=str(tmp_path / 'state'), SHELL='/bin/bash',
                           OTEL_SDK_DISABLED='true', XDG_CONFIG_HOME=str(tmp_path)).items():
        monkeypatch.setenv(key, value)
    return tmp_path


def test_install_no_service_and_repair(home, monkeypatch):
    settings = home / '.claude/settings.json'
    settings.parent.mkdir()
    settings.write_text(json.dumps({'theme': 'dark', 'hooks': {'SessionStart': [{'hooks': [{'command': 'keep'}]}]}}))
    for _ in range(2):
        assert cli.main(['install', '--no-service', '--claude-launcher', 'ccmorph']) == 0
    stable = home / '.local/bin/tmuxr'
    assert stable.resolve() == home / '.local/libexec/tmuxr' / cli.VERSION / 'bin/tmuxr'
    assert subprocess.check_output([stable, '--version'], text=True).strip() == cli.VERSION
    assert settings.read_text().count('tmuxc-register.sh') == 1
    assert settings.stat().st_mode & 0o777 == 0o600
    inode = settings.stat().st_ino
    profile = home / '.config/ccmorph/profiles/new/settings.json'
    profile.parent.mkdir(parents=True)
    profile.write_text('{}')
    runtime.write(home / 'state/config.json', {**cli.load_config(), 'servers': []})
    assert cli.main(['doctor']) == 1
    assert cli.main(['service-reconcile']) == 1
    monkeypatch.setenv('XPC_SERVICE_NAME', cli.SERVICE_LABEL)
    assert cli.main(['service-reconcile']) == 0
    assert cli.main(['doctor']) == 0
    assert settings.stat().st_ino == inode
    assert 'tmuxc-release.sh' in profile.read_text()
    assert cli.main(['uninstall']) == 0
    assert 'tmuxc' not in settings.read_text() + profile.read_text()
    assert 'keep' in settings.read_text() and 'dark' in settings.read_text()
    assert not stable.is_symlink() and (home / 'state/config.json').exists()


def test_installed_hooks_track_only_identity(home, monkeypatch):
    assert cli.main(['install', '--no-service']) == 0
    payload = Path(runtime.load_config('install.json')['payloadRoot'])
    profile = str(home / '.config/ccmorph/profiles/team')
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', profile)
    data = json.dumps({'session_id': '1' * 36, 'cwd': '/repo', 'prompt': 'confidential-payload'})
    def hook(event):
        subprocess.run(['bash', payload / f'hooks/tmuxc-{event}.sh'], text=True, input=data, check=True)
    hook('register')
    path, = (home / 'state/active').glob('claude-*.json')
    assert 'confidential-payload' not in path.read_text()
    assert json.loads(path.read_text())['env'] == {'CLAUDE_CONFIG_DIR': profile}
    hook('release')
    assert not path.exists()


@pytest.fixture
def server(home, monkeypatch):
    tmux = shutil.which('tmux')
    if not tmux:
        pytest.skip('tmux required')
    with tempfile.TemporaryDirectory(dir='/tmp') as d:
        sock = d + '/socket'
        def call(*args, check=True):
            return subprocess.run([tmux, '-f', '/dev/null', '-S', sock, *args], check=check,
                                  text=True, capture_output=True).stdout.strip()
        monkeypatch.setenv('XPC_SERVICE_NAME', cli.SERVICE_LABEL)
        assert cli.main(['install', '--no-service']) == 0
        config = cli.load_config()
        config['servers'][0].update(socketMode='path', socketValue=sock)
        config['providerStartTimeoutSeconds'] = 0
        runtime.write(home / 'state/config.json', config)
        try:
            yield call
        finally:
            call('kill-server', check=False)


def test_windows_layout_and_guard(server, home):
    path = home / 'work space'
    path.mkdir()
    server('new-session', '-d', '-s', 'work', '-n', 'first', '-x', '140', '-y', '50', '-c', str(path))
    server('set', '-gw', 'pane-base-index', '1', ';', 'split-window', '-h', '-c', str(home),
           ';', 'split-window', '-v', '-c', str(home), ';', 'select-pane', '-t', 'work:0.2',
           ';', 'new-window', '-t', 'work:5', '-n', 'second', '-c', str(home))
    server('new-session', '-d', '-s', 'mirror', '-t', 'work')
    server('select-window', '-t', 'mirror:0')
    def read_layout():
        return server('list-panes', '-aF', '#{session_name}:#{window_index}.#{pane_index} #{window_name} '
                      '#{pane_current_path} #{window_active} #{pane_active} #{pane_width}x#{pane_height}')

    def settled_layout():
        import time
        deadline = time.monotonic() + 5.0
        while True:
            out = read_layout()
            lines = out.splitlines()
            if len(lines) == 8 and all(str(home) in line for line in lines) and str(path) in out:
                return out
            if time.monotonic() >= deadline:
                return out
            time.sleep(0.02)

    expected = settled_layout()
    assert cli.main(['save']) == 0
    assert cli.main(['restore']) == 1
    assert settled_layout() == expected
    server('kill-server')
    assert cli.main(['restore']) == 0
    assert settled_layout() == expected
    assert cli.main(['wait', '--timeout', '0']) == 0


def test_service_round_trip_all_assistants(server, home, monkeypatch):
    tools = {'claude': '--resume', 'codex': 'resume', 'pi': '--session', 'hermes': '--resume'}
    monkeypatch.setenv('PATH', f"{home}:{os.environ['PATH']}")
    # Real shell commands, with providers confined to this home. A tmux signal acknowledges each launch.
    sock = cli.load_config()['servers'][0]['socketValue']
    launcher = home / 'capture.py'
    launcher.write_text("import subprocess,sys,pathlib\n"
                        "tool = pathlib.Path(sys.argv[2]).name\n"
                        "(pathlib.Path.home() / (tool + '.args')).write_text(' '.join(sys.argv[3:]))\n"
                        f"subprocess.run(['tmux','-S',{sock!r},'wait-for','-S',tool],check=True)\n")
    runtime.write(home / 'state/config.json', {**cli.load_config(), 'sandboxLauncher': str(launcher)})
    for i, tool in enumerate(tools):
        exe = home / tool
        exe.write_text('#!/bin/sh\nexit 1\n')
        exe.chmod(0o755)
        if i:
            server('new-window', '-t', f'work:{i}', '-c', str(home))
        else:
            server('new-session', '-d', '-s', 'work', '-c', str(home))
        pid = int(server('display-message', '-pt', f'work:{i}', '#{pane_pid}'))
        runtime.write(home / f'state/active/{tool}-{pid}.json', dict(pid=pid, tool=tool, cwd=str(home),
                      session_id=f'{i:08}-1111-4111-8111-111111111111', env={'OTHER': 'confidential-payload'}))
    assert cli.main(['service-reconcile']) == 0
    assert cli.main(['service-reconcile']) == 0
    bundle = cli.current_bundle('default')
    assert 'confidential-payload' not in (bundle / 'agents.json').read_text()
    assert len(json.loads((bundle / 'agents.json').read_text())) == 4
    assert cli.main(['doctor', '--strict']) == 0
    server('kill-server')
    assert cli.main(['service-reconcile']) == 0
    for i, (tool, verb) in enumerate(tools.items()):
        server('wait-for', tool)
        assert (home / f'{tool}.args').read_text() == f'{verb} {i:08}-1111-4111-8111-111111111111'
    assert cli.main(['service-reconcile']) == 0
    pending = json.loads((cli.current_bundle('default') / 'agents.json').read_text())
    assert len(pending) == 4 and all(a['_pendingCarry'] for a in pending)


@pytest.mark.parametrize('defect', ['server', 'socket', 'checksum', 'symlink'])
def test_unsafe_bundle_never_starts_server(server, home, defect):
    server('new-session', '-d', '-s', 'work')
    assert cli.main(['save']) == 0
    server('kill-server')
    root = cli.current_bundle('default')
    if defect == 'symlink':
        link = root.parent / 'current'
        link.unlink()
        link.symlink_to(home)
    else:
        path = root / 'metadata.json'
        path.chmod(0o600)
        path.write_text(json.dumps({**runtime.read(path), {'server': 'serverId', 'socket': 'socket',
                                                           'checksum': 'createdAt'}[defect]: 'wrong'}))
        path.chmod(0o444)
        if defect != 'checksum':
            sums = root / 'SHA256SUMS'
            sums.chmod(0o600)
            sums.write_text(recovery.checksums(root))
            sums.chmod(0o444)
    assert cli.main(['restore']) == 4
    assert not server('list-sessions', check=False)


def test_pid_beats_argv_and_profile_is_tied_to_identity(home):
    sid = '11111111-1111-4111-8111-111111111111'
    path = home / 'state/active/claude-42.json'
    runtime.write(path, dict(session_id=sid, ppid=42, env={'CLAUDE_CONFIG_DIR': '/x/.config/ccmorph/profiles/work'}))
    tree = {'1': [('2', 'bash', 'Wed Feb 12 12:00:00 2020')],
            '2': [('42', 'claude --resume wrong', 'Wed Feb 12 12:00:00 2020')]}
    pane = {'pane_pid': '1', 'pane_current_path': '/repo'}
    agent = assistants.resolve(pane, tree, assistants.records(), [], {'claudeLauncher': 'ccmorph'})
    assert agent['providerSessionId'] == sid and agent['launcherState'] == {'profile': 'work'}
    assert 'ccmorph run work --resume' in recovery.launch_command(agent, {})
