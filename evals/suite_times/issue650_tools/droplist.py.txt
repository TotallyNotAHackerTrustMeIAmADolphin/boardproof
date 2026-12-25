import subprocess,ast,re,os
sha=subprocess.run(["git","merge-base","HEAD","origin/main"],capture_output=True,text=True).stdout.strip()
def fns(src): return {n.name for n in ast.walk(ast.parse(src)) if isinstance(n,ast.FunctionDef) and n.name.startswith("test")}
fs=[f for f in subprocess.run(["git","ls-tree","-r","--name-only",sha,"tests"],capture_output=True,text=True).stdout.split() if re.match(r"tests/test_\w+\.py$",f)]
out=[];tot=allf=0
for f in fs:
    m=fns(subprocess.run(["git","show",f"{sha}:{f}"],capture_output=True,text=True).stdout);h=fns(open(f).read()) if os.path.exists(f) else set()
    allf+=len(m);d=sorted(m-h);tot+=len(d)
    if d: out.append(f"{f}: {len(d)} of {len(m)}\n"+"".join(f"    {x}\n" for x in d))
open("evals/suite_times/issue650_dropped_tests.txt","w").write(f"# Issue 650: the test functions of main ({sha[:8]}) that the cut leaves out, {tot} of {allf}.\n# They can be read with: git show {sha[:8]}:<file>\n\n"+"".join(out));print(tot,allf,len(out),"files")
