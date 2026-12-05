#!/bin/bash
# Offline test: expects 1 cannibalization row that wakes (red pandas, 2 pages after url normalisation), 1 locale_twins row (no wake),
# 2 low-CTR pages (a at pos 4.6->5 floor 2%: 1.25% ; b at pos 9 floor 1%: 0%); c has CTR 12% so is not flagged. 2nd run is silent.
D=$(cd "$(dirname "$0")/.." && pwd); T=$(mktemp -d); P=${SEO_PY:-python3}; f=0
$P $D/gsc_opportunities.py --fixture $D/tests/fixture --sites example --no-meta --out $T/o --state $T/s.json | tail -1; rc=${PIPESTATUS[0]}
[ $rc = 10 ] && echo "PASS first run exit 10" || { echo "FAIL first run rc=$rc"; f=1; }
n=$(tail -n +2 $T/o/example_cannibalization.csv | wc -l); [ $n = 2 ] && echo PASS "cannibalization rows=2 (incl. 1 locale_twins)" || { echo "FAIL cannib rows $n"; f=1; }
grep -q "locale_twins" $T/o/example_cannibalization.csv && echo PASS locale_twins marked || { echo FAIL twins; f=1; }
n=$(tail -n +2 $T/o/example_low_ctr.csv | wc -l); [ $n = 2 ] && echo PASS "low-ctr rows=2" || { echo "FAIL low ctr rows $n"; f=1; }
grep -q "blogs/c" $T/o/example_low_ctr.csv && { echo "FAIL c flagged"; f=1; } || echo PASS "high-CTR page not flagged"
$P $D/gsc_opportunities.py --fixture $D/tests/fixture --sites example --no-meta --out $T/o2 --state $T/s.json | tail -1; rc=${PIPESTATUS[0]}
[ $rc = 0 ] && echo "PASS second run exit 0" || { echo "FAIL second rc=$rc"; f=1; }
rm -rf $T; exit $f
