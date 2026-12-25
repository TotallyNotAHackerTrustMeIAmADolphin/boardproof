#!/bin/bash
S=SCRATCH; cd $S/mut; export FIRED_LOG=$S/fired.log
python scripts/run_tests.py --timeout 200 $(cat $S/selb.$1) 2>&1 | tail -8 | cut -c1-250
wc -l $FIRED_LOG
cd CHECKOUT; BOARDPROOF_REPO=TotallyNotAHackerTrustMeIAmADolphin/boardproof python scripts/issues.py show 650 > $S/650.new; diff $S/650.txt $S/650.new | grep "^>" | grep -v "^> --- comment [0-9]* of"; mv $S/650.new $S/650.txt; date -u +%T
