import ast,glob,re,csv
from collections import Counter
S="SCRATCH/"
F={l.split("\t")[0] for l in open(S+"fired.log")}
mods={re.sub(r".*/","",l.split(":")[0])[:-3] for l in open(S+"sites.txt") if l.split()[0] not in F}-{"dru","write_layer"}
done={l.strip() for l in open(S+"sel_b.txt")}
est=Counter()
for r in csv.reader(open(S+"probe_times.tsv"),delimiter="\t",quoting=csv.QUOTE_NONE):
    if r[0]!="seconds": est[re.sub(r"\[.*","",r[3])]+=float(r[0])
out=[]
for p in sorted(glob.glob("tests/test_*.py")):
    if re.match("tests/test_(verify_board|gate_|batch|rung|autonomy|ratchets|git_|docs|issues|write_guard|tool_registry|usage)",p): continue
    s=open(p).read()
    used={m for m in mods if re.search(rf"\b{m}\b",s)} 
    toolish=re.search(r"set_paper|title_block|sheet_pins|sheet_edit|set_prop|sheet_symbols|create_sheets|move_region|add_text|sheet_rename|adopt",p)
    if not used and not toolish: continue
    if used<={"schematic","routing","checkpoint"} and not toolish: continue
    for n in ast.parse(s).body:
        ns=[n] if isinstance(n,ast.FunctionDef) else [m for m in n.body if isinstance(m,ast.FunctionDef)] if isinstance(n,ast.ClassDef) else []
        for m in ns:
            seg=ast.get_source_segment(s,m)
            i=p+"::"+(n.name+"::" if isinstance(n,ast.ClassDef) else "")+m.name
            if m.name.startswith("test") and re.search(r"monkeypatch|corrupt|_refused|erified|CRITICAL|hook|drc=",seg) and i: out.append(i)
open(S+"sel_m.txt","w").write("\n".join(out)+"\n")
print(len(out),round(sum(est[i] for i in out)),"s est",sum(1 for i in out if not est[i]),"without estimate");print(Counter({re.sub("::.*","",i):0 for i in out}).__len__(),"files")
G=Counter()
for i in out:G[i.split("::")[0]]+=est[i]
print(G.most_common(25))
