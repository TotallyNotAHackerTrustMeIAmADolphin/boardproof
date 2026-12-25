import sys,glob,os,re,collections;S="SCRATCH/";sys.path.insert(0,S)
from sum import load
T={}
pre=sorted({re.sub(r"(-gw\d)?\.out$","",os.path.basename(p)) for p in glob.glob(S+"times/*.out")},key=lambda n:max(os.path.getmtime(x) for x in glob.glob(S+f"times/{n}*.out")))
for n in pre:
    if n.startswith(("rA","rB","ab2","a1","a2")): continue
    for p in [n+".out"]+[f"{n}-gw{i}.out" for i in range(4)]:
        if os.path.exists(S+"times/"+p): T.update(load(p[:-4]))
ids=[l.strip() for l in open(S+"collected.txt") if "::" in l]
have=[t for t in ids if t in T];print(len(ids),"collected",len(have),"timed",round(sum(T[t] for t in have)),"s =",round(sum(T[t] for t in have)/240,1),"min")
F=collections.Counter();G=collections.Counter()
for t in have:F[t.split("::")[0]]+=T[t]
print(collections.Counter(t.split("::")[0] for t in ids if t not in T).most_common(5))
for f,s in F.most_common(20):print(f"{s:6.0f} {f[6:-3]}")
def grp(f):
    if re.search(r"verify_board|gate_|output_gate|muted|copper_shorts|net_propag|open_links|rule_files|dru|stored_fill|stale_fill|zone_refill|schematic_parity|issue643|verify_b2|rule_(base|loos)|drc_(comp|before|lab)|shared_item",f):return "a"
    if re.search(r"write_guard|write_layer|kicad_lock|write_serial|census|content_loss|line_breaks|checkpoint",f):return "b (files of their own)"
    if re.search(r"ratchets|tool_registry|docs|wiki|batch_gate|run_tests|git_|agent|publish|issues|lint|playbook|hook|skill|krt_required",f):return "e"
    return "b self-checks, c, d"
H=collections.Counter()
for f,s in F.items():H[grp(f)]+=s
print({k:round(v) for k,v in H.items()})
