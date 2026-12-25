#!/bin/bash
S=SCRATCH; cd $S/mut; export MUT_MAP=$S/map.json MUT_OUT=$S/mut.out
mapfile -t A < <(sed -n "$1p" $S/ids.txt)
python scripts/run_tests.py --timeout 200 -p mutplug "${A[@]}" 2>&1 | tail -2 | cut -c1-200
