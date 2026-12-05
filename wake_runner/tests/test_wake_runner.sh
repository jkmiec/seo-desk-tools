#!/bin/bash
# Offline test of wake_runner using fake tools. Exits 0 if all assertions pass.
set -u
D=$(cd "$(dirname "$0")/.." && pwd); T=$(mktemp -d); R="python3 $D/wake_runner.py --jobs $D/tests/fake/jobs.json --runs-dir $T"
fail=0; chk(){ if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (got '$2' want '$3')"; fail=1; fi; }
$R run ok >/dev/null; chk "ok exit 0" $? 0; [ ! -f $T/WAKE.json ]; chk "no WAKE.json after silent run" $? 0
$R run wake >/dev/null; chk "wake exit 10" $? 10; chk "WAKE.json pending=1" "$(python3 -c "import json;print(json.load(open('$T/WAKE.json'))['pending'])")" 1
$R run bad >/dev/null; chk "first exit-2 returns 2" $? 2; chk "first exit-2 no new event" "$(python3 -c "import json;print(len(json.load(open('$T/WAKE.json'))['events']))")" 1
$R run bad >/dev/null; chk "repeated exit-2 wakes" $? 10; chk "WAKE.json has 2 events" "$(python3 -c "import json;print(len(json.load(open('$T/WAKE.json'))['events']))")" 2
$R run noprefix >/dev/null; chk "missing prefix = error(2)" $? 2
$R run ok >/dev/null; chk "ok resets streak" "$(python3 -c "import json;print(json.load(open('$T/state.json'))['tools']['ok']['fail_streak'])")" 0
chk "cron match Mon 06:15" "$($R due 2026-12-07T06:15:00-08:00 | sort | tr "\n" " ")" "ok wake "
chk "cron no match Tue" "$($R due 2026-12-08T06:15:00-08:00)" "ok"
$R ack --all >/dev/null; chk "ack clears pending" "$(python3 -c "import json;print(json.load(open('$T/WAKE.json'))['pending'])")" 0
ls $T/ok/*.log >/dev/null 2>&1; chk "log written" $? 0
# daemon starts, is single-instance, and runs the every-minute job
$R ensure >/dev/null; sleep 3; $R ensure | grep -q "daemon up"; chk "ensure idempotent" $? 0
P=$(python3 -c "import json;print(json.load(open('$T/daemon.json'))['pid'])"); kill -0 $P; chk "daemon alive" $? 0
sleep 70; chk "daemon ran ok job on schedule" "$(grep -c 'run ok' $T/daemon.log)" "1"
kill $P; rm -rf $T; exit $fail
