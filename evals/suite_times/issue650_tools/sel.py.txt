import ast,glob,re,sys
root=sys.argv[1];out=[]
for p in sorted(glob.glob(root+"/tests/test_*.py")):
    f=p.split("/tests/")[1]
    if re.match("test_(verify_board|gate_|batch|rung|autonomy|ratchets|git_|docs|issues|write_guard_tools)",f): continue
    s=open(p).read()
    for n in ast.parse(s).body:
        ns=[n] if isinstance(n,ast.FunctionDef) else [m for m in n.body if isinstance(m,ast.FunctionDef)] if isinstance(n,ast.ClassDef) else []
        for m in ns:
            if m.name.startswith("test") and re.search(r"not_verified|NotVerified|corrupt|self_check|mismatch|_fires|staged|is_caught",ast.get_source_segment(s,m)+m.name):
                out.append(f"tests/{f}::"+(n.name+"::" if isinstance(n,ast.ClassDef) else "")+m.name)
print("\n".join(out))
