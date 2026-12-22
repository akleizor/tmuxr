#!/bin/bash
[ "${CLAUDE_CODE_ENVIRONMENT_KIND:-}" = bridge ] && exit 0
exec python3 -I "$(dirname "$0")/../src/track.py" "$PPID" release
