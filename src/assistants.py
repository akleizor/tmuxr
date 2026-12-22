"""Resolve IDs only within a pane process tree. Never persist process arguments."""
from collections import defaultdict
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

from recovery import PROVIDERS, PROFILE_RE, RecoveryError
from runtime import run, state_root


def processes():
    children = defaultdict(list)
    output = run(['ps', '-Aww', '-o', 'pid=,ppid=,lstart=,args='], env={**os.environ, 'LC_ALL': 'C'}).stdout
    for line in output.splitlines():
        fields = line.split(None, 7)
        if len(fields) == 8 and fields[0].isdigit():
            pid, parent, *date, command = fields
            children[parent].append((pid, command, ' '.join(date)))
    return children


def family(tree, root):
    todo = [root]
    seen = set()
    for pid in todo:
        if pid in seen:
            continue
        seen.add(pid)
        for child, command, date in tree.get(pid, []):
            yield child, command, date, pid
            todo.append(child)


def provider(command):
    words = command.split(None, 2)
    name = Path(words[0]).name
    if len(words) > 1 and re.fullmatch(r'node|python[\d.]*|bun', name, re.I):
        name = Path(words[1]).name.removesuffix('.js')
    if name in PROVIDERS:
        return name
    if re.fullmatch(r'\d+\.\d+\.\d+', name):
        return 'claude'
    return None


def hookless_claude(pid):
    flags = '-Eww' if sys.platform == 'darwin' else 'eww'
    output = run(['ps', flags, '-p', str(pid)], check=False).stdout
    return 'CLAUDE_CODE_SIMPLE=' in output or '--bare' in output.split()


def codex_id(pid, cwd, started):
    home = Path(os.getenv('CODEX_HOME', Path.home() / '.codex'))
    tags = home / 'session-tags.jsonl'
    if tags.exists():
        for line in reversed(tags.read_text().splitlines()):
            tag = json.loads(line)
            if str(tag.get('pid')) == pid:
                return tag['session']
    db = max(home.glob('state_*.sqlite'), key=lambda p: p.stat().st_mtime, default=None)
    if db:
        with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
            rows = conn.execute('SELECT id FROM threads WHERE cwd=? AND archived=0 AND updated_at>=? LIMIT 2',
                                (cwd, started)).fetchall()
            if len(rows) == 1:
                return rows[0][0]
    return None


def profile(record, siblings, parent, sid, prior):
    path = Path((record.get('env') or {}).get('CLAUDE_CONFIG_DIR') or '')
    if path.parent.name == '.claude-profiles' or path.parent.parts[-3:] == ('.config', 'ccmorph', 'profiles'):
        return path.name
    adapter = Path.home() / '.config/ccmorph/libexec/ccmorph-adapter'
    for _, command, _ in siblings:
        words = command.split()
        if len(words) > 2 and words[1] == str(adapter) and ['--parent-pid', parent] in [words[i:i+2] for i in range(len(words))]:
            return words[2]
    for a in prior:
        if a['provider'] == 'claude' and a['providerSessionId'] == sid and not a.get('_pendingCarry'):
            return a['launcherState'].get('profile', '')
    return ''


def records():
    result = defaultdict(list)
    for path in (state_root() / 'active').glob('*-*.json'):
        tool, pid = path.stem.split('-', 1)
        if tool in PROVIDERS and pid.isdigit():
            result[pid].append((tool, path))
    return result


def resolve(pane, tree, active, prior, config):
    root = pane['pane_pid']
    candidates = list(family(tree, root))
    # A pane can exec the assistant instead of keeping a wrapper shell.
    if root in active or pane.get('pane_current_command') in PROVIDERS:
        candidates[:0] = [(pid, cmd, date, pp) for pp, rows in tree.items() for pid, cmd, date in rows if pid == root]
    unresolved = None
    for pid, command, date, parent in candidates:
        tool = provider(command)
        record = {}
        started = int(time.mktime(time.strptime(date, '%a %b %d %H:%M:%S %Y')))
        for name, path in active.get(pid, []):
            if path.stat().st_mtime < started or tool and name != tool:
                continue
            record = json.loads(path.read_text())
            if str(record.get('pid', record.get('ppid', pid))) != pid or record.get('tool', name) != name:
                raise RecoveryError('PID record mismatch')
            tool = name
            break
        if not tool:
            continue
        sid = record.get('session_id')
        if not sid and tool == 'hermes':
            registry = Path(os.getenv('HERMES_HOME', Path.home() / '.hermes')) / 'runtime/active_sessions.json'
            if registry.exists():
                entries = json.loads(registry.read_text())['entries']
                ids = [e['session_id'] for e in entries if str(e['pid']) == pid]
                if len(ids) == 1:
                    sid = ids[0]
        if not sid:
            match = re.search(r'(?:^| )(?:--resume|--session(?:-id)?|-r|resume)[ =]([\w.-]+)(?: |$)', command)
            sid = match[1] if match else None
        if not sid and tool == 'codex':
            sid = codex_id(pid, pane['pane_current_path'], started)
        if not sid:
            if tool != 'claude' or not hookless_claude(pid):
                unresolved = tool
            continue
        state = {}
        if tool == 'claude' and config.get('claudeLauncher') == 'ccmorph':
            name = profile(record, tree[parent], parent, sid, prior)
            if not PROFILE_RE.fullmatch(name):
                raise RecoveryError('missing or invalid ccmorph profile')
            state['profile'] = name
        return dict(provider=tool, providerSessionId=sid, launcherAdapter='ccmorph' if state else 'native',
                    launcherState=state, cwd=record.get('cwd') or pane['pane_current_path'])
    if unresolved:
        raise RecoveryError(f"{unresolved} at {pane['coordinate']} lacks a session ID")
    return None


def detect(panes, prior, config):
    tree, active = processes(), records()
    live, pending, clear = [], [], []
    seen = set()
    for p in panes:
        if p['pane_id'] in seen:
            continue
        seen.add(p['pane_id'])
        agent = resolve(p, tree, active, prior, config)
        marker = p['@tmuxr-pending-agent']
        if agent and marker:
            clear.append(p['pane_id'])
        if not agent and marker:
            agent = {**json.loads(marker), '_pendingCarry': True}
        if agent:
            agent.update(sessionName=p['session_name'], coordinate=p['coordinate'],
                         windowIndex=int(p['window_index']), paneIndex=int(p['pane_index']))
            (pending if agent.get('_pendingCarry') else live).append(agent)
    for a in pending:
        if not any((a['provider'], a['providerSessionId']) == (b['provider'], b['providerSessionId']) for b in live):
            live.append(a)
    return live, clear
