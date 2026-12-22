"""Claude hook entry point. The wrapper supplies its parent, not the hook shell."""
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path


def owner(parent):
    pid = parent
    for _ in range(5):
        row = subprocess.run(['ps', '-o', 'ppid=,comm=', '-p', pid], capture_output=True, text=True).stdout.split(None, 1)
        if len(row) != 2:
            break
        if Path(row[1].strip()).name == 'claude':
            return int(pid)
        pid = row[0]
    return int(parent)


def main():
    data = json.load(sys.stdin)
    sid = data.get('session_id')
    if not sid:
        return
    pid = owner(sys.argv[1])
    folder = Path(os.getenv('TMUXR_HOME', Path.home() / '.local/share/tmuxr')) / 'active'
    path = folder / f'claude-{pid}.json'
    if sys.argv[2] == 'release':
        if path.exists() and json.loads(path.read_text()).get('session_id') == sid:
            path.unlink(missing_ok=True)
        return
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile('w', dir=folder, delete=False) as f:
        json.dump(dict(session_id=sid, tool='claude', pid=pid, ppid=pid, cwd=data.get('cwd'),
                       timestamp=datetime.now(timezone.utc).isoformat(),
                       env={'CLAUDE_CONFIG_DIR': os.getenv('CLAUDE_CONFIG_DIR', '')}), f)
    os.replace(f.name, path)


if __name__ == '__main__':
    main()
