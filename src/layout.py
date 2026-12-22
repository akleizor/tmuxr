"""Capture tmux's own layout strings and replay them without running pane history."""
from collections import defaultdict
from pathlib import Path
import re

from recovery import RecoveryError

FIELDS = ('session_name window_index pane_index pane_id pane_pid pane_current_command window_id window_layout '
          'window_width window_height window_active pane_active window_zoomed_flag window_last_flag '
          'session_group automatic-rename window_name pane_title pane_current_path @tmuxr-pending-agent').split()
FORMAT = '\t'.join('#{' + field + '}' for field in FIELDS)


def capture(call):
    panes = []
    for line in call('list-panes', '-a', '-F', FORMAT).splitlines():
        row = line.split('\t')
        if len(row) != len(FIELDS):
            raise RecoveryError('invalid tmux pane fields')
        p = dict(zip(FIELDS, row))
        p['coordinate'] = f"{p['session_name']}:{p['window_index']}.{p['pane_index']}"
        panes.append(p)
    if not panes:
        raise RecoveryError('empty pane list')
    return panes


def topology(panes):
    return {(p['coordinate'], p['pane_id'], p['pane_pid'], p['window_layout']) for p in panes}


def legacy(text):
    rows = [line.split('\t') for line in text.splitlines()]
    windows = {(r[1], r[2]): r for r in rows if r[0] == 'window'}
    panes = []
    for r in rows:
        if r[0] != 'pane':
            continue
        _, session, index, active, flags, pane, title, cwd, focus = r[:9]
        w = windows[session, index]
        size = re.match(r'\w+,(\d+)x(\d+)', w[6])
        if not size:
            raise RecoveryError('invalid saved window size')
        p = dict(session_name=session, window_index=index, pane_index=pane, window_id=f'{session}:{index}',
                 coordinate=f'{session}:{index}.{pane}', window_layout=w[6], window_name=w[3][1:],
                 window_width=size[1], window_height=size[2], pane_title=title, pane_current_path=cwd[1:].replace('\\ ', ' '),
                 window_active=active, pane_active=focus, window_last_flag=str(int('-' in flags)),
                 window_zoomed_flag=str(int('Z' in flags)), session_group='')
        p['automatic-rename'] = '1' if w[-1].endswith(' on') else '0'
        panes.append(p)
    for r in rows:
        if r[0] == 'grouped_session':
            for p in panes:
                if p['session_name'] == r[2]:
                    p['session_group'] = r[2]
            panes.extend([{**p, 'session_name': r[1], 'coordinate': r[1] + ':' + p['coordinate'].split(':')[1],
                           'window_active': str(int(p['window_index'] == r[4].lstrip(':')))}
                          for p in panes if p['session_name'] == r[2]])
    return panes


def directory(p):
    path = Path(p['pane_current_path'])
    return str(path if path.is_absolute() and path.is_dir() else Path.home())


def replay(call, panes):
    sessions = defaultdict(lambda: defaultdict(list))
    for p in panes:
        sessions[p['session_name']][p['window_index']].append(p)
    groups, linked = {}, {}
    for session, windows in sessions.items():
        first = next(iter(windows.values()))[0]
        group = first['session_group']
        if group and group in groups:
            call('new-session', '-d', '-s', session, '-t', '=' + groups[group])
        else:
            groups[group] = session
            for index, rows in windows.items():
                p = rows[0]
                target = f'={session}:{index}'
                if p is first:
                    current = call('new-session', '-dP', '-F', '#{window_id}', '-s', session, '-x', p['window_width'],
                                   '-y', p['window_height'], '-c', directory(p)).strip()
                    call('set-option', '-t', '=' + session + ':', 'renumber-windows', 'off')
                    if call('display-message', '-pt', current, '#{window_index}').strip() != index:
                        call('move-window', '-s', current, '-t', target)
                if p['window_id'] in linked:
                    # Replace only the new session's bootstrap window, never an existing user's pane.
                    call('link-window', '-k' if p is first else '-d', '-s', linked[p['window_id']], '-t', target)
                    continue
                if p is not first:
                    call('new-window', '-d', '-t', target, '-c', directory(p))
                linked[p['window_id']] = target
                call('set-window-option', '-t', target, 'pane-base-index', p['pane_index'])
                call('rename-window', '-t', target, p['window_name'])
                if p['automatic-rename'] in ('1', 'on'):
                    call('set-window-option', '-t', target, 'automatic-rename', 'on')
                for prev, row in zip(rows, rows[1:]):
                    call('split-window', '-dt', target + '.' + prev['pane_index'], '-c', directory(row))
                    call('select-layout', '-t', target, 'tiled')
                call('select-layout', '-t', target, p['window_layout'])
                for row in rows:
                    pane = target + '.' + row['pane_index']
                    call('select-pane', '-t', pane, '-T', row['pane_title'])
                    if row['pane_active'] == '1':
                        call('select-pane', '-t', pane)
                if p['window_zoomed_flag'] == '1':
                    call('resize-pane', '-Z', '-t', target)
        for flag in ('window_last_flag', 'window_active'):
            for index, rows in windows.items():
                if rows[0][flag] == '1':
                    call('select-window', '-t', f'={session}:{index}')
