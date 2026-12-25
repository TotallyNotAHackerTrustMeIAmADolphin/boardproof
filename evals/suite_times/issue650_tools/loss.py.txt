import re,csv,collections
S="SCRATCH/"
kept={l.strip() for l in open(S+"collected.txt") if "::" in l}
by=collections.defaultdict(set)
for l in open(S+"fired.log"):
    k,t=l.rstrip("\n").split("\t"); by[k].add(re.sub(r" \((call|setup|teardown)\)$","",t))
est={r[3]:float(r[0]) for r in csv.reader(open(S+"probe_times.tsv"),delimiter="\t",quoting=csv.QUOTE_NONE) if r[0]!="seconds"}
sites=[l.rstrip("\n") for l in open(S+"sites.txt") if not l.startswith("dru.py")]
never=[s for s in sites if s.split()[0] not in by]
loss=[s for s in sites if s.split()[0] in by and not by[s.split()[0]]&kept]
print(len(sites),"sites",len(sites)-len(never)-len(loss),"kept reach",len(loss),"only main",len(never),"none of the tests run")
todo={s.split()[0]:by[s.split()[0]] for s in loss};pick=[]
while todo:
    c=collections.Counter(t for v in todo.values() for t in v)
    b=max(c,key=lambda t:(c[t]/(est.get(t,3)+.3)));pick.append(b)
    todo={k:v for k,v in todo.items() if b not in v}
for s in loss: print("LOSS",s[:150])
print();print(round(sum(est.get(t,3) for t in pick)),"s for",len(pick));[print(est.get(t),t) for t in pick]
open(S+"back.txt","w").write("\n".join(pick)+"\n")
open(S+"never.txt","w").write("\n".join(never)+"\n")
