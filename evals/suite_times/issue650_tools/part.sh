#!/bin/bash
# part.sh NAME paths... : one run, per-test times into times/NAME*
S=SCRATCH; mkdir -p $S/times; n=$1; shift
cd CHECKOUT; rm -f $S/times/$n*.out
BOARDPROOF_TEST_TIMES=$S/times/$n.out python scripts/run_tests.py --timeout 420 -m "not network" "$@"
