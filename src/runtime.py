"""Standalone versioned installation, hook ownership and launchd."""
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

from recovery import ContractError, RecoveryError, SERVICE_LABEL, default_config, launchd_plist

PACKAGE = Path(__file__).resolve().parents[1]
VERSION = (PACKAGE / 'VERSION').read_text().strip()
PAYLOAD = ['VERSION', 'manifest.json', 'LICENSE', 'bin/tmuxr', 'bin/tmuxr-watchdog',
           'hooks/tmuxc-register.sh', 'hooks/tmuxc-release.sh', *['src/' + p.name for p in (PACKAGE / 'src').glob('*.py')]]
DOMAIN = f'gui/{os.getuid()}'


def state_root():
    return Path(os.getenv('TMUXR_HOME', Path.home() / '.local/share/tmuxr'))


def libexec():
    return Path(os.getenv('TMUXR_LIBEXEC', Path.home() / '.local/libexec/tmuxr'))


def log(message):
    with (state_root() / 'reconcile.log').open('a') as f:
        print(time.strftime('%Y-%m-%dT%H:%M:%S%z'), message, file=f)


def run(argv, *, check=True, timeout=30, env=None):
    return subprocess.run(argv, check=check, env=env, timeout=timeout, capture_output=True, text=True, errors='replace')


def executable(name):
    path = os.getenv(f'TMUXR_{name.upper()}_BIN') or shutil.which(name)
    if not path:
        raise RecoveryError(f'missing dependency: {name}')
    return path


def read(path):
    return json.loads(path.read_text())


def write(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write('\n')
    os.replace(f.name, path)


def load_config(name='config.json'):
    obj = read(state_root() / name)
    if not isinstance(obj, dict) or obj.get('schemaVersion') != 1:
        raise ContractError(f'invalid {name}')
    return obj


def owned(path):
    if path.is_symlink() or not path.is_dir() or path.parent.resolve() != libexec().resolve():
        return False
    manifest = read(path / 'manifest.json')
    return (manifest.get('name') == 'tmuxr' and manifest.get('version') == path.name
            and (path / 'VERSION').read_text().strip() == path.name)


def validate(payload):
    if not owned(payload) or not os.access(payload / 'bin/tmuxr', os.X_OK):
        raise RecoveryError('invalid runtime payload')
    for name in PAYLOAD:
        target = payload / name
        if target.is_symlink() or not target.is_file() or target.read_bytes() != (PACKAGE / name).read_bytes():
            raise RecoveryError(f'runtime mismatch: {name}')


def deploy(payload, cli):
    payload.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not payload.exists():
        with tempfile.TemporaryDirectory(dir=payload.parent) as tmp:
            stage = Path(tmp) / VERSION
            for name in PAYLOAD:
                (stage / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(PACKAGE / name, stage / name)
            stage.rename(payload)
    validate(payload)
    cli.parent.mkdir(parents=True, exist_ok=True)
    if cli.exists() and not cli.is_symlink():
        raise RecoveryError('refusing to replace unmanaged executable')
    with tempfile.TemporaryDirectory(dir=cli.parent) as tmp:
        link = Path(tmp) / 'tmuxr'
        link.symlink_to(payload / 'bin/tmuxr')
        link.replace(cli)


def bindings(payload):
    return {event: 'bash ' + shlex.quote(str(payload / f'hooks/tmuxc-{script}.sh'))
            for event, script in [('SessionStart', 'register'), ('SessionEnd', 'release')]}


def profiles():
    for root in ('.config/ccmorph/profiles', '.claude-profiles'):
        yield from (Path.home() / root).glob('*/settings.json')


def sync_hooks(config, receipt, previous=None, *, check=False, remove=False):
    payload = Path(receipt['payloadRoot'])
    commands = bindings(payload)
    if not remove:
        validate(payload)
        if receipt['hookBindings'] != commands:
            raise RecoveryError('hook binding mismatch')
    old = previous or receipt
    stale = set(old.get('hookCommands', [])) | set(old.get('hookBindings', {}).values())
    paths = {Path(receipt['settingsPath'])}
    if config.get('claudeLauncher') == 'ccmorph':
        paths.update(profiles())
    former = set(map(Path, old.get('settingsPaths', [])))
    if remove or len(former) > 1:
        former.update(profiles())
    if remove:
        former.update(paths)
        paths.clear()
    managed = {p.resolve() for p in paths}
    for path in paths | former:
        if not path.exists() and path not in paths:
            continue
        path = path.resolve()
        manage = path in managed
        data = read(path) if path.exists() else {}
        before = json.dumps(data, sort_keys=True)
        hooks = data.setdefault('hooks', {}) if manage else data.get('hooks', {})
        for event, command in commands.items():
            cleaned = []
            for group in hooks.get(event, []):
                kept = [h for h in group['hooks'] if h.get('command') not in stale | set(commands.values())]
                if kept:
                    cleaned.append({**group, 'hooks': kept})
            if manage:
                cleaned.append({'matcher': '', 'hooks': [{'type': 'command', 'command': command}]})
            if cleaned:
                hooks[event] = cleaned
            elif hooks.get(event):
                del hooks[event]
        if json.dumps(data, sort_keys=True) != before or (manage and path.stat().st_mode & 0o777 != 0o600):
            if check:
                raise RecoveryError('hook settings drift')
            write(path, data)
    return sorted(map(str, paths))


def reap(receipt):
    old = receipt.get('supersededPayloads', [])
    if not old or re.search(r'(^|[ /])claude(?:\s|$)', run(['ps', '-Aww', '-o', 'args=']).stdout, re.M):
        return
    for path in map(Path, old):
        if owned(path) and path.resolve() != Path(receipt['payloadRoot']).resolve():
            shutil.rmtree(path)
    receipt['supersededPayloads'] = []
    write(state_root() / 'install.json', receipt)


def health(receipt):
    plist = plistlib.loads(Path(receipt['plistPath']).read_bytes())
    args = plist['ProgramArguments']
    if len(args) == 4 and Path(args[0]).name == 'tcc-host':
        args = args[1:]
    if (plist['Label'] != SERVICE_LABEL or args[1:] != [receipt['stableCli'], 'service-reconcile']
            or not all(shutil.which(dep, path=plist['EnvironmentVariables']['PATH']) for dep in ('tmux', 'python3'))):
        raise RecoveryError('launchd command or PATH mismatch')
    result = run(['launchctl', 'print', f'{DOMAIN}/{SERVICE_LABEL}'])
    if 'state = running' in result.stdout:
        return 'running'
    code = re.search(r'last exit code = (-?\d+)', result.stdout)
    if not code:
        return 'waiting'
    if code[1] != '0':
        raise RecoveryError(f'last exit code {code[1]}')
    return 'successful'


def install(args):
    root = state_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    config = load_config() if (root / 'config.json').exists() else default_config()
    interval = args.interval if args.interval is not None else config['intervalSeconds']
    if interval < 60:
        raise ContractError('interval must be at least 60 seconds')
    config.update(intervalSeconds=interval, claudeLauncher=args.claude_launcher or config['claudeLauncher'])
    config.pop('ccmorphSource', None)
    for key, path in [('claudePreResumeExecutable', args.claude_pre_resume), ('sandboxLauncher', args.sandbox_launcher)]:
        if path:
            file = Path(path).expanduser().absolute()
            if not file.is_file() or (key == 'claudePreResumeExecutable' and not os.access(file, os.X_OK)):
                raise ContractError(f'unavailable {key}')
            config[key] = str(file)
    deps = [Path(executable(name)) for name in ('tmux', 'python3')]
    python = deps[1]
    if PACKAGE in python.parents or (sys.prefix != sys.base_prefix and Path(sys.prefix) in python.parents):
        python = python.resolve()
    receipt_path = root / 'install.json'
    old = load_config('install.json') if receipt_path.exists() else {}
    payload = libexec() / VERSION
    cli = Path(os.getenv('TMUXR_CLI', Path.home() / '.local/bin/tmuxr'))
    deploy(payload, cli)
    retired = set(old.get('supersededPayloads', [])) | {old.get('payloadRoot', '')}
    receipt = dict(schemaVersion=1, payloadRoot=str(payload), stableCli=str(cli), sourceRoot=str(PACKAGE),
                   settingsPath=str(os.getenv('TMUXR_CLAUDE_SETTINGS', Path.home() / '.claude/settings.json')),
                   hookBindings=bindings(payload), hookCommands=list(bindings(payload).values()),
                   supersededPayloads=sorted(retired - {'', str(payload)}),
                   serviceBackend='none' if args.no_service else 'launchd')
    receipt['settingsPaths'] = sync_hooks(config, receipt, old)
    write(root / 'config.json', config)
    if not args.no_service:
        plist = Path(os.getenv('TMUXR_PLIST', Path.home() / f'Library/LaunchAgents/{SERVICE_LABEL}.plist'))
        plist.parent.mkdir(parents=True, exist_ok=True)
        search = [str(p.parent) for p in deps] + '/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin'.split(':')
        plist.write_bytes(launchd_plist(str(python), str(cli), interval, root / 'launchd.log',
                                       search_path=':'.join(dict.fromkeys(search))))
        receipt['plistPath'] = str(plist)
    write(receipt_path, receipt)
    if not args.no_service and not args.no_load:
        run(['launchctl', 'bootout', DOMAIN, receipt['plistPath']], check=False)
        run(['launchctl', 'bootstrap', DOMAIN, receipt['plistPath']])
        deadline = time.monotonic() + 150
        while health(receipt) != 'successful':
            if time.monotonic() >= deadline:
                raise RecoveryError('launchd first cycle did not complete')
            time.sleep(0.5)
    reap(receipt)
    print(f'installed tmuxr {VERSION}')


def uninstall(config):
    receipt = load_config('install.json')
    sync_hooks(config, receipt, remove=True)
    if 'plistPath' in receipt:
        run(['launchctl', 'bootout', DOMAIN, receipt['plistPath']], check=False)
        Path(receipt['plistPath']).unlink(missing_ok=True)
    cli, payload = Path(receipt['stableCli']), Path(receipt['payloadRoot'])
    if cli.is_symlink() and cli.resolve() == (payload / 'bin/tmuxr').resolve():
        cli.unlink()
    for path in [payload, *map(Path, receipt.get('supersededPayloads', []))]:
        if owned(path):
            shutil.rmtree(path)
    (state_root() / 'install.json').unlink()
