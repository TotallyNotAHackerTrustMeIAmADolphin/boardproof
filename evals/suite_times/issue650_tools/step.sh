#!/bin/bash
S=SCRATCH; cd CHECKOUT; export BOARDPROOF_REPO=TotallyNotAHackerTrustMeIAmADolphin/boardproof
( m=0; while :; do r=$(ps -eo rss,args | grep "[s]ys.stdin.readline" | sort -rn | awk 'NR==1{print $1}'); [ "${r:-0}" -gt $m ] && m=$r && echo $m > $S/rss; sleep 2; done ) & P=$!
$S/part.sh p$1 $(cat $S/parts/$1) 2>&1 | grep -vE "^(boardproof.__file__|rootdir|log)" | tail -30
kill $P; echo "largest worker $(( $(cat $S/rss) / 1024 )) MB"; rm -f $S/rss
python $S/sum.py "p$1*" 5 5
python scripts/issues.py show 650 > $S/650.new; diff $S/650.txt $S/650.new | grep "^>" | grep -v "^> --- comment [0-9]* of [0-9]* by"; mv $S/650.new $S/650.txt; date -u +%T
