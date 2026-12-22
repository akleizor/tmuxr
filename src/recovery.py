"""Immutable snapshots, assistant commands and launchd contract."""
from __future__ import annotations

import hashlib
import json
import plistlib
import re
import secrets
import shlex
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
SERVICE_LABEL = "com.svc.tmuxr"
PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
PROVIDERS = {"claude", "codex", "pi", "hermes"}


class RecoveryError(RuntimeError):
    pass


class ContractError(RecoveryError):
    pass


class IntegrityError(RecoveryError):
    pass


# Interactive ProcessType so launchd-restored tmux servers inherit user-class scheduling.
USER_PROCESS_TYPE = "Interactive"


def default_config(home: Path | None = None) -> dict[str, Any]:
    home = home or Path.home()
    return {
        "schemaVersion": SCHEMA_VERSION,
        "intervalSeconds": 300,
        "claudeLauncher": "native",
        "claudePreResumeExecutable": "",
        "sandboxLauncher": "",
        "servers": [{
            "id": "default",
            "socketMode": "label",
            "socketValue": "default",
            "autoRestore": True,
            "maxBundleAgeSeconds": 172800,
        }],
    }


def launch_command(agent: dict[str, Any], config: dict[str, Any]) -> str:
    """Shell line that resumes one agent the way the user's own launchers do.

    Agents start with TMUX= (present but empty), matching the interactive
    claude()/pi() wrappers. With `sandboxLauncher` configured, the agent runs
    under that launcher exactly like `sandcastle <exe> ...`; an unresolvable
    executable is refused by the launcher, never run unprotected. The path is
    resolved binary-only (zsh `whence -p`, bash `type -P`): `command -v` would
    return the user's claude()/pi() shell functions instead.
    """
    provider = agent.get("provider")
    sid = str(agent.get("providerSessionId") or "")
    if provider not in PROVIDERS or not sid:
        raise ContractError("launcher received malformed agent record")
    safe_sid = shlex.quote(sid)
    adapter = agent.get("launcherAdapter", "native")
    sandbox = str(config.get("sandboxLauncher") or "")
    if "\n" in sandbox or "\r" in sandbox:
        raise ContractError("sandbox launcher path is malformed")

    def run(exe: str, args: str) -> str:
        if sandbox:
            return (f"TMUX= command python3 {shlex.quote(sandbox)} -- "
                    f"\"$(whence -p {exe} 2>/dev/null || type -P {exe})\" {args}")
        return f"TMUX= command {exe} {args}"

    if adapter == "native":
        if provider == "claude":
            return run("claude", f"--resume {safe_sid}")
        if provider == "codex":
            return run("codex", f"resume {safe_sid}")
        if provider == "hermes":
            return run("hermes", f"--resume {safe_sid}")
        return run("pi", f"--session {safe_sid}")
    if adapter != "ccmorph" or provider != "claude":
        raise ContractError(f"unsupported launcher adapter: {adapter!r} for {provider!r}")
    profile = str((agent.get("launcherState") or {}).get("profile") or "")
    if not PROFILE_RE.fullmatch(profile):
        raise ContractError(f"invalid ccmorph profile: {profile!r}")
    # ccmorph ships an executable on PATH; a sourced shell copy goes stale and
    # shadows it. Fail closed: never fall back to native Claude under the wrong account.
    return (f"if command -v ccmorph >/dev/null 2>&1; then {run('ccmorph', f'run {shlex.quote(profile)} --resume {safe_sid}')}; "
            f"else printf '%s\\n' 'tmuxr: ccmorph unavailable' >&2; fi")


def launchd_plist(python_bin: str, cli_path: str, interval: int, log_path: Path,
                   label: str = SERVICE_LABEL,
                   search_path: str = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin") -> bytes:
    if interval < 60:
        raise ContractError("launchd interval must be at least 60 seconds")
    payload = {
        "Label": label,
        "ProgramArguments": [python_bin, cli_path, "service-reconcile"],
        "RunAtLoad": True,
        "StartInterval": interval,
        "EnvironmentVariables": {"PATH": search_path},
        "StandardOutPath": str(log_path),
        "StandardErrorPath": str(log_path),
        # Interactive: restore starts the tmux server from this job and the
        # server and every pane inherit its scheduling class; Standard still
        # clamps to 20, below the 31 a terminal-started server gets.
        "ProcessType": USER_PROCESS_TYPE,
    }
    return plistlib.dumps(payload, sort_keys=True)


FILES = ('layout.txt', 'agents.json', 'metadata.json')


def checksums(root):
    return ''.join(f'{hashlib.sha256((root / name).read_bytes()).hexdigest()}  {name}\n' for name in FILES)


def validate(panes, agents):
    coords = {p['coordinate'] for p in panes}
    if not coords or len(coords) != len(panes):
        raise IntegrityError('empty or duplicate panes')
    seen = set()
    for a in agents:
        key = tool, sid = a['provider'], a['providerSessionId']
        expected = f"{a['sessionName']}:{a['windowIndex']}.{a['paneIndex']}"
        if expected not in coords or expected != a['coordinate'] or key in seen:
            raise IntegrityError('duplicate or misplaced assistant')
        if tool not in PROVIDERS or not (PROFILE_RE if tool == 'hermes' else UUID_RE).fullmatch(sid):
            raise IntegrityError(f'invalid {tool} session ID')
        launch_command(a, {})
        coords.remove(expected)
        seen.add(key)


def publish(root, server, panes, agents, quarantine):
    validate(panes, agents)
    now = datetime.now(timezone.utc)
    name = now.strftime('%Y%m%dT%H%M%SZ-') + secrets.token_hex(4)
    meta = dict(schemaVersion=2, bundleId=name, serverId=server['id'], createdAt=now.isoformat(),
                socket=[server['socketMode'], server['socketValue']], layoutPaneCount=len(panes),
                agentCount=len(agents), trustState='quarantined' if quarantine else 'trusted')
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp) / name
        stage.mkdir()
        for file, value in zip(FILES, (panes, agents, meta)):
            (stage / file).write_text(json.dumps(value, indent=2) + '\n')
        (stage / 'SHA256SUMS').write_text(checksums(stage))
        (stage / 'COMPLETE').write_text('complete\n')
        for path in stage.iterdir():
            path.chmod(0o444)
        stage.rename(root / name)
        (root / name).chmod(0o555)
    return root / name


def read_bundle(root, server):
    if root.is_symlink() or {p.name for p in root.iterdir()} != {*FILES, 'COMPLETE', 'SHA256SUMS'}:
        raise IntegrityError('invalid bundle payload')
    if any(p.is_symlink() or not p.is_file() or p.stat().st_mode & 0o222 for p in root.iterdir()):
        raise IntegrityError('unsealed bundle')
    if (root / 'SHA256SUMS').read_text() != checksums(root) or (root / 'COMPLETE').read_text() != 'complete\n':
        raise IntegrityError('incomplete bundle or checksum mismatch')
    layout, agents, meta = ((root / file).read_text() for file in FILES)
    agents, meta = json.loads(agents), json.loads(meta)
    if meta['serverId'] != server['id'] or meta['trustState'] != 'trusted' or meta['bundleId'] != root.name:
        raise IntegrityError('untrusted bundle or server identity mismatch')
    if meta['schemaVersion'] == 1:
        from layout import legacy
        panes = legacy(layout)
    elif meta['schemaVersion'] == 2 and meta['socket'] == [server['socketMode'], server['socketValue']]:
        panes = json.loads(layout)
    else:
        raise IntegrityError('socket or schema mismatch')
    validate(panes, agents)
    if len(agents) != meta['agentCount'] or len(panes) != meta['layoutPaneCount'] and meta['schemaVersion'] != 1:
        raise IntegrityError('bundle count mismatch')
    return meta, panes, agents
