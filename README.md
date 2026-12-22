# tmuxr

Save and recover tmux layouts and Claude Code, Codex, Pi and Hermes sessions on macOS.
Requires Python 3.10+, tmux 3.x and the CLIs you resume. No tmux plugins are required.

```sh
bin/tmuxr install --no-service  # external scheduler, e.g. svc
bin/tmuxr doctor
bin/tmuxr drill                 # disposable server on a private socket
```

Use `install` without `--no-service` for a standalone LaunchAgent. Add
`--claude-launcher ccmorph` for profile-aware Claude sessions. The stable
`~/.local/bin/tmuxr` points to a versioned copy in `~/.local/libexec/tmuxr`.

Run `tmuxr` to wait for recovery and attach, `tmuxr status` to inspect config,
or `tmuxr doctor --strict` to check freshness. See [operations](references/operations.md).
