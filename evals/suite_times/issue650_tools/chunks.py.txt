"""Plan parts of whole files, about 240 summed seconds each, longest first; files already measured are left out."""
import csv,re,glob,os,sys
sys.path.insert(0,"SCRATCH")
from collections import defaultdict
S="SCRATCH/"
est={r[3]:float(r[0]) for r in csv.reader(open(S+"probe_times.tsv"),delimiter="\t",quoting=csv.QUOTE_NONE) if r[0]!="seconds"}
import sys as _s;from sum import load
est.update({t:v for t,v in load("p*").items()});est.update(load("q1*"));est.update(load("g2*"));est.update(load("h2*"))
ids=[l.strip() for l in open(S+"collected.txt") if "::" in l]
F=defaultdict(float);U=0
for t in ids:
    if t not in est: U+=1
    F[t.split("::")[0]]+=est.get(t,0.15)
done=set(sys.argv[1:])
parts=[]
for f,s in sorted(F.items(),key=lambda x:-x[1]):
    if f in done: continue
    for p in parts:
        if p[0]+s<=330: p[0]+=s;p[1].append(f);break
    else: parts.append([s,[f]])
os.makedirs(S+"parts",exist_ok=True)
for x in glob.glob(S+"parts/*"): os.remove(x)
for i,(s,fs) in enumerate(parts,1):
    open(S+f"parts/{i:02d}","w").write("\n".join(fs)+"\n")
    print(f"{i:02d} {s:6.0f} {len(fs):3d} {' '.join(os.path.basename(x)[5:-3] for x in fs[:6])}")
print(len(ids),"tests",U,"without estimate",round(sum(F.values())),"s")
