#!/bin/bash
set -u
span_helper="$HOME/.agents/lib/harness/session_start_span.py"
span_python=$(command -v python3 || command -v python)
if [[ ${OTEL_SDK_DISABLED:-} != [Tt][Rr][Uu][Ee] && -n $span_python && -f $span_helper ]] &&
   span_clock=$("$span_python" -I "$span_helper" clock </dev/null 2>/dev/null) &&
   read -r span_start span_tick <<< "$span_clock"; then
  record_span() {
    local result=$1
    "$span_python" -I "$span_helper" finish claude.tmuxr-register "$span_start" "$span_tick" "$result" \
      </dev/null >/dev/null 2>&1 || :
    exit "$result"
  }
  trap 'record_span "$?"' EXIT
fi
[ "${CLAUDE_CODE_ENVIRONMENT_KIND:-}" = bridge ] && exit 0
python3 -I "$(dirname "$0")/../src/track.py" "$PPID" register
