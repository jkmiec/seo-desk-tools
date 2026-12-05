#!/bin/bash
# Called from ~/.bashrc on interactive/login shells and by the SEO agent routines' first step. Starts the wake_runner scheduler if it is not running.
# Silent, no exec, no FD changes; a no-op when the daemon heartbeat is fresh.
[ -n "${SEO_WAKE_ENSURE_DONE:-}" ] && exit 0
export SEO_WAKE_ENSURE_DONE=1
( /usr/bin/python3 "$(cd "$(dirname "$0")" && pwd)/wake_runner.py" ensure >/dev/null 2>&1 & )
exit 0
