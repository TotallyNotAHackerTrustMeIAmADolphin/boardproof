import json,re,csv,collections,glob,os,sys
S="SCRATCH/"
kept={l.strip() for l in open(S+"collected.txt") if "::" in l}
est={r[3]:float(r[0]) for r in csv.reader(open(S+"probe_times.tsv"),delimiter="\t",quoting=csv.QUOTE_NONE) if r[0]!="seconds"}
by=collections.defaultdict(set)
for l in open(S+"fired.log"):
    k,t=l.rstrip("\n").split("\t")
    if not k.startswith("dru.py"): by[k].add(re.sub(r" \((call|setup|teardown)\)$","",t))
res=collections.defaultdict(dict)
if os.path.exists(S+"mut.out"):
    for l in open(S+"mut.out"):
        k,o,t=l.rstrip("\n").split("\t");res[k][t]=o
killed={k for k,v in res.items() if "failed" in v.values()}
if len(sys.argv)>1:
    for k in sorted(by):
        if k not in killed and by[k]&kept: print("SURVIVES" if set(res[k])>=by[k]&kept else "open",k,len(res[k]),"of",len(by[k]&kept))
    print(len(killed),"killed of",len([k for k in by if by[k]&kept]));sys.exit()
used={};
for k in sorted(by):
    if k in killed: continue
    c=sorted((t for t in by[k]&kept if t not in res[k] and t not in used),key=lambda t:est.get(t,3))
    if c: used[c[0]]=k
json.dump(used,open(S+"map.json","w"));open(S+"ids.txt","w").write("\n".join(used)+"\n");print(len(used),"pairs",round(sum(est.get(t,3) for t in used)),"s")
