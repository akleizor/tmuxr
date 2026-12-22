#!/usr/bin/env python3
"""tmuxr command-line interface."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Generator

import recovery as rec
from recovery import ContractError, IntegrityError, RecoveryError, SERVICE_LABEL
import runtime
import assistants
import layout

EXIT_USAGE = 2
EXIT_RUNTIME = 1
VERSION = runtime.VERSION
RESTORING_OPTION = "@tmuxr-restoring"
PENDING_OPTION = "@tmuxr-pending-agent"
state_root = runtime.state_root
log = runtime.log
load_config = runtime.load_config


def server_record(config: dict[str, Any], server_id: str) -> dict[str, Any]:
    # Reject invalid IDs before callers can probe tmux or use the ID in a path.
    validate_server_id(server_id)
    for server in config.get("servers", []):
        if server.get("id") == server_id:
            return server
    raise RecoveryError(f"server is not enrolled: {server_id}")


def tmux_base(server: dict[str, Any]) -> list[str]:
    tmux = runtime.executable("tmux")
    mode = server.get("socketMode")
    value = str(server.get("socketValue") or "")
    if mode == "label" and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        return [tmux, "-L", value]
    if mode == "path" and value.startswith("/") and "\n" not in value:
        return [tmux, "-S", value]
    raise RecoveryError(f"invalid socket config for {server.get('id')}")


def tmux(server: dict[str, Any], *args: str, check: bool = True, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return runtime.run(tmux_base(server) + list(args), check=check, timeout=timeout)


def server_env() -> dict[str, str]:
    # A tmux server copies its starter's env into every pane, and panes' login shells rebuild
    # the rest. Keep only what a login needs: an agent starter leaked its session ids and its
    # route proxy (an HTTPS_PROXY to the RC edge sends every pane's Claude to the gateway).
    keep = {"HOME", "USER", "LOGNAME", "SHELL", "PATH", "LANG", "TERM", "TMPDIR", "SSH_AUTH_SOCK"}
    return {k: v for k, v in os.environ.items() if k in keep or k.startswith("LC_")}


def server_alive(server: dict[str, Any]) -> bool:
    result = tmux(server, "show-options", "-s", "-v", "exit-empty", check=False)
    return result.returncode == 0


def restoring(server: dict[str, Any]) -> bool:
    return tmux(server, "show-options", "-sqv", RESTORING_OPTION).stdout.strip() == "1"


@contextlib.contextmanager
def server_lock(server_id: str) -> Generator[None, None, None]:
    validate_server_id(server_id)
    locks = state_root() / "locks"
    locks.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = locks / f"{server_id}.lock"
    with path.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RecoveryError(f"recovery lock is held for {server_id}") from exc
        yield


def server_root(server_id: str) -> Path:
    validate_server_id(server_id)
    return state_root() / "servers" / server_id


def current_link(server_id: str) -> Path:
    return server_root(server_id) / "current"


def current_bundle(server_id: str) -> Path | None:
    link = current_link(server_id)
    if not link.is_symlink():
        return None
    target = link.resolve()
    root = server_root(server_id).resolve()
    if target.parent != root:
        raise IntegrityError("current pointer escapes server root")
    return target


def advance_current(server_id: str, bundle: Path) -> None:
    directory = server_root(server_id)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    relative = os.path.relpath(bundle, directory)
    tmp = directory / f".current.{os.getpid()}"
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    tmp.symlink_to(relative)
    os.replace(tmp, current_link(server_id))


def _remove_bundle(path: Path) -> None:
    path.chmod(0o700)
    for child in path.rglob("*"):
        if child.is_symlink():
            continue
        child.chmod(0o700 if child.is_dir() else 0o600)
    shutil.rmtree(path)


def prune_bundles(server_id: str, preserve: Path | set[Path]) -> list[Path]:
    """Keep only current/quarantined bundle(s); remove owned history."""
    keep = {preserve.resolve()} if isinstance(preserve, Path) else {p.resolve() for p in preserve}
    root = server_root(server_id)
    removed: list[Path] = []
    roots = (root, root / "quarantine")
    for parent in roots:
        for path in parent.iterdir() if parent.is_dir() else ():
            if path.is_symlink() or not path.is_dir() or path.resolve() in keep:
                continue
            if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}", path.name):
                continue
            _remove_bundle(path)
            removed.append(path)
    return removed


def shell_at(server: dict[str, Any], coordinate: str) -> bool:
    result = tmux(server, "display-message", "-t", f"={coordinate}", "-p", "#{pane_current_command}", check=False)
    cmd = result.stdout.strip().lstrip("-")
    return result.returncode == 0 and cmd in {"bash", "zsh", "fish", "sh", "dash", "ksh", "tcsh", "csh", "nu"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tmuxr", description="When: save or recover tmux sessions; run without arguments to attach.")
    parser.add_argument("--version", action="version", version=VERSION)
    sub = parser.add_subparsers(dest="command")
    parser.set_defaults(command="attach", server="default", timeout=600.0)
    p = sub.add_parser("install")
    p.add_argument("--interval", type=int)
    p.add_argument("--claude-launcher", choices=("native", "ccmorph"))
    p.add_argument("--sandbox-launcher",
                   help="optional launcher script run as: python3 <path> -- <agent-exe> <args>")
    p.add_argument("--claude-pre-resume", help="optional executable invoked as <path> <session-id> before Claude launch")
    p.add_argument("--no-service", action="store_true")
    p.add_argument("--no-load", action="store_true", help=argparse.SUPPRESS)
    p = sub.add_parser("uninstall")
    p.add_argument("--purge-state", action="store_true")
    p = sub.add_parser("doctor")
    p.add_argument("--strict", action="store_true")
    p = sub.add_parser("save")
    p.add_argument("--server", default="default")
    sub.add_parser("reconcile")
    sub.add_parser("service-reconcile", help="check and recover sessions (launchd only)")
    p = sub.add_parser("wait", help="block until the server is restored, then exit")
    p.add_argument("--server", default="default")
    p.add_argument("--timeout", type=float, default=600,
                   help="seconds to wait before giving up (default 600)")
    sub.add_parser("drill")
    sub.add_parser("status")
    sub.add_parser("watchdog", help="check strict recovery health and notify once per incident")
    p = sub.add_parser("restore")
    p.add_argument("--server", default="default")
    p = sub.add_parser("server")
    server_sub = p.add_subparsers(dest="server_action", required=True)
    server_sub.add_parser("list")
    p = server_sub.add_parser("enable")
    p.add_argument("id")
    p.add_argument("--label")
    p.add_argument("--socket")
    p.add_argument("--max-bundle-age", type=int, default=172800)
    p = server_sub.add_parser("disable")
    p.add_argument("id")
    p = server_sub.add_parser("remove")
    p.add_argument("id")
    return parser



def validate_server_id(sid):
    if not isinstance(sid, str) or not rec.PROFILE_RE.fullmatch(sid):
        raise ContractError('server id must be one path component; invalid id escapes server root')
    root = state_root() / 'servers' / sid
    if any(p.is_symlink() for p in (root.parent, root, root / 'quarantine')):
        raise ContractError('symlink escapes server root')


def configure_server(config, args):
    servers = config['servers']
    action = args.server_action
    if action == 'list':
        for s in servers:
            print(f"{s['id']}\t{s['socketMode']}:{s['socketValue']}\tautoRestore={str(s.get('autoRestore', True)).lower()}")
        return
    sid = args.id
    validate_server_id(sid)
    if action == 'enable':
        if args.label and args.socket:
            raise ContractError('choose --label or --socket')
        item = dict(id=sid, socketMode='path' if args.socket else 'label', socketValue=args.socket or args.label or sid,
                    autoRestore=True, maxBundleAgeSeconds=args.max_bundle_age)
        for s in servers:
            if (s['id'] == sid) != (tmux_base(s) == tmux_base(item)):
                raise ContractError('server id and socket already bound')
        tmux_base(item)
        config['servers'] = [s for s in servers if s['id'] != sid] + [item]
    else:
        server = server_record(config, sid)
        if action == 'disable':
            server['autoRestore'] = False
        else:
            with server_lock(sid):
                if server.get('autoRestore', True) or server_alive(server):
                    raise RecoveryError('refusing removal of active server')
                root = server_root(sid)
                if root.is_dir():
                    _remove_bundle(root)
                servers.remove(server)
    runtime.write(state_root() / 'config.json', config)


def snapshot(config, sid, *, allow_shells=False):
    server = server_record(config, sid)
    def call(*args):
        return tmux(server, *args).stdout
    with server_lock(sid):
        if not server_alive(server) or restoring(server):
            raise RecoveryError('server not ready')
        call('set', '-s', 'exit-empty', 'off', ';', 'set', '-s', 'exit-unattached', 'off', ';',
             'set', '-g', 'destroy-unattached', 'off')
        if not call('list-sessions').strip():
            return None
        old = current_bundle(sid)
        _, previous, prior = rec.read_bundle(old, server) if old else ({}, [], [])
        for _ in range(2):
            panes = layout.capture(call)
            agents, clear = assistants.detect(panes, prior, config)
            if layout.topology(panes) == layout.topology(layout.capture(call)):
                break
        else:
            raise RecoveryError('topology changed during capture')
        if not agents and not allow_shells:
            current_link(sid).unlink(missing_ok=True)
            prune_bundles(sid, set())
            return None
        for p in panes:
            for key in ('pane_pid', 'pane_current_command', PENDING_OPTION):
                p.pop(key, None)
        collapse = len(previous) >= 4 and len(panes) <= 3 and len(panes) * 2 < len(previous)
        root = server_root(sid)
        bundle = rec.publish(root / 'quarantine' if collapse else root, server, panes, agents, collapse)
        if not collapse:
            advance_current(sid, bundle)
            for pane in clear:
                tmux(server, 'set', '-pu', '-t', pane, PENDING_OPTION, check=False)
        prune_bundles(sid, {bundle, old} if collapse and old else {bundle})
        log(f'snapshot {sid}: {bundle.name} panes={len(panes)} agents={len(agents)} quarantined={collapse}')
        return bundle


def resume(server, agents, config, actual):
    pending = {}
    for a in agents:
        coord = a['coordinate']
        pane = actual[coord]['pane_id']
        try:
            tmux(server, 'set', '-pt', pane, PENDING_OPTION, json.dumps(a))
            repair = config.get('claudePreResumeExecutable')
            if repair and a['provider'] == 'claude':
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    runtime.run([repair, a['providerSessionId']], timeout=180)
            if not shell_at(server, coord):
                log(f'restore: not an idle shell at {coord}')
                continue
            command = rec.launch_command(a, config)
            cwd = a.get('cwd')
            if cwd:
                command = f'cd -- {shlex.quote(cwd)} && {command}'
            tmux(server, 'send-keys', '-lt', pane, command, ';', 'send-keys', '-t', pane, 'Enter')
            pending[coord] = a['provider']
        except (OSError, subprocess.SubprocessError, RecoveryError):
            log(f'restore: failed to launch at {coord}')
    deadline = time.monotonic() + config.get('providerStartTimeoutSeconds', 180)
    while pending and time.monotonic() < deadline:
        tree = assistants.processes()
        for coord, tool in list(pending.items()):
            if any(assistants.provider(cmd) == tool for _, cmd, *_ in assistants.family(tree, actual[coord]['pane_pid'])):
                del pending[coord]
        if pending:
            time.sleep(0.5)
    if pending:
        log(f'restore: unverified agents at {list(pending)}')


def restore(config, sid, bundle=None, *, launch_agents=True, allow_shells=False):
    server = server_record(config, sid)
    def call(*args):
        return tmux(server, *args).stdout
    with server_lock(sid):
        if server_alive(server):
            raise RecoveryError('refusing restore: target server is alive')
        bundle = bundle or current_bundle(sid)
        if not bundle:
            raise RecoveryError('no trusted bundle')
        _, panes, agents = rec.read_bundle(bundle, server)
        if launch_agents and not agents and not allow_shells:
            raise RecoveryError('refusing shell-only restore')
        if server_alive(server):
            raise RecoveryError('target became live')
        anchor = 'tmuxr-' + os.urandom(8).hex()
        args = ['new-session', '-dP', '-F', '#{pid}', '-s', anchor, '-c', str(Path.home()),
                ';', 'set', '-s', RESTORING_OPTION, '1']
        owner = runtime.run(tmux_base(server) + args, env=server_env()).stdout.strip()
        try:
            if call('list-sessions', '-F', '#{session_name}').splitlines() != [anchor]:
                raise RecoveryError('unexpected sessions during restore')
            layout.replay(call, panes)
            actual = {p['coordinate']: p for p in layout.capture(call) if p['session_name'] != anchor}
            if set(actual) != {p['coordinate'] for p in panes}:
                raise RecoveryError('layout restore incomplete')
        except Exception:
            # Never tear down another server, or a session created by a concurrent client.
            if call('display-message', '-p', '#{pid}').strip() == owner:
                names = set(call('list-sessions', '-F', '#{session_name}').splitlines())
                if anchor in names and names <= {anchor, *(p['session_name'] for p in panes)}:
                    call('kill-server')
                elif anchor in names:
                    call('kill-session', '-t', '=' + anchor, ';', 'set', '-su', RESTORING_OPTION)
            raise
        call('kill-session', '-t', '=' + anchor, ';', 'set', '-su', RESTORING_OPTION)
        if launch_agents:
            resume(server, agents, config, actual)
        log(f'restore {sid}: {bundle.name} panes={len(panes)} agents={len(agents)}')
        return bundle


def service_reconcile(config):
    ok = True
    try:
        receipt = load_config('install.json')
        runtime.sync_hooks(config, receipt)
        runtime.reap(receipt)
        for pid, records in assistants.records().items():
            try:
                os.kill(int(pid), 0)
            except ProcessLookupError:
                for _, path in records:
                    path.unlink(missing_ok=True)
            except PermissionError:
                continue
    except Exception as exc:
        log(f'maintenance: ERROR {exc}')
        ok = False
    for server in config['servers']:
        sid = server['id']
        try:
            validate_server_id(sid)
            if server_alive(server):
                snapshot(config, sid)
            elif server.get('autoRestore', True) and current_bundle(sid):
                restore(config, sid)
        except Exception as exc:
            if isinstance(exc.__cause__, BlockingIOError):
                continue
            ok = False
            log(f'reconcile {sid}: ERROR {exc}')
            print(f'{sid}: {exc}', file=sys.stderr)
    return ok


def doctor(config, strict):
    failures = []
    def check(name, ok, detail):
        print('PASS' if ok else 'FAIL', name, detail)
        if not ok:
            failures.append(name)
    for dep in ('tmux', 'python3'):
        path = shutil.which(dep)
        check('dependency:' + dep, bool(path), path)
    try:
        receipt = load_config('install.json')
        payload = Path(receipt['payloadRoot'])
        cli = Path(receipt['stableCli'])
        check('runtime:cli', cli.is_symlink() and cli.resolve() == (payload / 'bin/tmuxr').resolve(), cli)
        runtime.sync_hooks(config, receipt, check=True)
        check('claude-hook', True, payload)
        if receipt['serviceBackend'] == 'launchd':
            status = runtime.health(receipt)
            check('service:launchd', status != 'waiting', status)
    except Exception as exc:
        check('installation', False, exc)
    for s in config['servers']:
        sid = s['id']
        try:
            root = current_bundle(sid)
            live = strict and server_alive(s)
            disabled = not live and not s.get('autoRestore', True)
            if not root:
                check('bundle:' + sid, not strict or disabled, 'none yet')
                continue
            meta, _, _ = rec.read_bundle(root, s)
            check('bundle:' + sid, True, root.name)
            if strict and not disabled:
                age = time.time() - rec.datetime.fromisoformat(meta['createdAt'].replace('Z', '+00:00')).timestamp()
                limit = max(600, config['intervalSeconds'] * 2) if live else s.get('maxBundleAgeSeconds', 172800)
                check('capture:' + sid, age <= limit, f'age={int(age)}s max={limit}s')
        except Exception as exc:
            check('bundle:' + sid, False, exc)
    return not failures


def wake():
    runtime.run(['launchctl', 'kickstart', f'{runtime.DOMAIN}/{SERVICE_LABEL}'])


def wait_ready(config, sid, timeout):
    server = server_record(config, sid)
    if not server_alive(server):
        root = current_bundle(sid)
        if root:
            rec.read_bundle(root, server)
        wake()
    deadline = time.monotonic() + timeout
    while not server_alive(server) or restoring(server):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)
    return True


def attach(config, sid, timeout):
    if not wait_ready(config, sid, timeout):
        raise RecoveryError('timed out waiting for restore')
    argv = tmux_base(server_record(config, sid)) + ['attach']
    os.execv(argv[0], argv)


def drill():
    with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
        sid = 'drill-' + Path(tmp).name
        server = dict(id=sid, socketMode='path', socketValue=tmp + '/socket')
        config = {'servers': [server]}
        try:
            tmux(server, 'new-session', '-d', '-s', 'alpha', ';', 'split-window', '-d', ';', 'new-session', '-d', '-s', 'beta')
            snapshot(config, sid, allow_shells=True)
            tmux(server, 'kill-server')
            bundle = restore(config, sid, launch_agents=False)
            print(f'PASS drill: 3 exact panes restored from {bundle.name}')
        finally:
            tmux(server, 'kill-server', check=False)
            if server_root(sid).exists():
                _remove_bundle(server_root(sid))
            (state_root() / 'locks' / f'{sid}.lock').unlink(missing_ok=True)


def main(argv=None):
    args = build_parser().parse_args(argv)
    cmd = args.command
    try:
        if cmd == 'install':
            runtime.install(args)
            return 0
        if cmd == 'service-reconcile' and os.getenv('XPC_SERVICE_NAME') != SERVICE_LABEL:
            raise RecoveryError('service-reconcile may only be launched by launchd')
        config = load_config()
        if cmd == 'attach':
            attach(config, args.server, args.timeout)
        elif cmd == 'server':
            configure_server(config, args)
        elif cmd == 'uninstall':
            runtime.uninstall(config)
            if args.purge_state:
                for server in config['servers']:
                    if server_alive(server):
                        for pane in tmux(server, 'list-panes', '-aF', '#{pane_id}').stdout.split():
                            tmux(server, 'set', '-pu', '-t', pane, PENDING_OPTION)
                _remove_bundle(state_root())
        elif cmd == 'doctor':
            return int(not doctor(config, args.strict))
        elif cmd == 'save':
            print(snapshot(config, args.server, allow_shells=True) or 'no sessions')
        elif cmd == 'restore':
            print(restore(config, args.server, launch_agents=True, allow_shells=True))
        elif cmd == 'reconcile':
            wake()
        elif cmd == 'service-reconcile':
            return int(not service_reconcile(config))
        elif cmd == 'wait':
            return int(not wait_ready(config, args.server, args.timeout))
        elif cmd == 'drill':
            drill()
        elif cmd == 'status':
            print(json.dumps(config, indent=2))
        elif cmd == 'watchdog':
            return subprocess.run([runtime.PACKAGE / 'bin/tmuxr-watchdog'], check=False).returncode
        return 0
    except ContractError as exc:
        print(f'configuration error: {exc}', file=sys.stderr)
        return EXIT_USAGE
    except IntegrityError as exc:
        print(f'integrity error: {exc}', file=sys.stderr)
        return 4
    except (OSError, ValueError, TypeError, KeyError, RecoveryError, subprocess.SubprocessError) as exc:
        print(f"recovery error: {exc} {getattr(exc, 'stderr', '') or ''}", file=sys.stderr)
        return EXIT_RUNTIME


if __name__ == '__main__':
    raise SystemExit(main())
