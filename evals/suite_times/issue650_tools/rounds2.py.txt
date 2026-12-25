import json,sys
sys.argv=["x"];exec(open("SCRATCH/rounds.py").read().split("used={}")[0])
used={}
for k in sorted(by):
    if k in killed or not by[k]&kept: continue
    c=sorted((t for t in by[k] if t not in res[k] and t not in used),key=lambda t:est.get(t,3))
    print(k,"untried kept",len([t for t in c if t in kept]),"main only",len([t for t in c if t not in kept]))
    if c: used[c[0]]=k
json.dump(used,open(S+"map.json","w"));open(S+"ids.txt","w").write("\n".join(used)+"\n");print(len(used),"pairs")
