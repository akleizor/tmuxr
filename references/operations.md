# Operations

`com.svc.tmuxr` runs `tmuxr service-reconcile` at login and every five minutes.
`tmuxr reconcile` wakes that job. Each cycle repairs missing Claude hooks, removes
expired PID records and reconciles each enrolled server under a nonblocking lock.
Use `server list`, `server enable ID --label LABEL` or `--socket PATH`, and
`server disable ID` to control automatic recovery. `server remove ID` deletes the
retired server's snapshots only when disabled and offline.

State lives under `~/.local/share/tmuxr` (`TMUXR_HOME`). Claude hooks and the Pi
extension write `active/<tool>-<pid>.json` with `session_id`, `cwd` and process
identity. Codex and Hermes records use the same convention. The resolver also
reads native resume arguments, Codex tags or a unique active thread, and Hermes
active leases. Only a validated profile name is retained for ccmorph. Optional
`--sandbox-launcher` wraps every resume; `--claude-pre-resume` runs before Claude.

`save` captures all panes, including ordinary shells. `restore` replays the selected
server's trusted snapshot only when the server is absent. Both take `--server ID`.
Automatic recovery retires shell-only captures. A failed launch stays marked on its
pane until a live assistant replaces it. Commands and scrollback are not replayed.

`servers/ID/current` points to a sealed bundle. Version 2 reads existing version 1
bundles and binds new ones to both server ID and configured socket. A sharp pane
count collapse goes to `quarantine` without replacing `current`. Review
`reconcile.log` for failures. `watchdog` alerts once per sustained incident.
`uninstall` retains recovery data unless `--purge-state` is given.
