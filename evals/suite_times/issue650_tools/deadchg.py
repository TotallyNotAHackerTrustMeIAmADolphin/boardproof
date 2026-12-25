"""tests main changed since the old base that the merged tree does not hold"""
import ast,subprocess
def src(ref,f):
    r=subprocess.run(["git","show",f"{ref}:{f}"],capture_output=True,text=True);return r.stdout if r.returncode==0 else ""
def fns(s):
    return {n.name:ast.get_source_segment(s,n)+"|"+"".join(ast.unparse(d) for d in n.decorator_list) for n in ast.walk(ast.parse(s)) if isinstance(n,ast.FunctionDef)}
B="eeb732aa5c69651ed1c1091594b325a2289d8fce";M="origin/main"
for f in subprocess.run(["git","diff","--name-only",B,M,"--","tests"],capture_output=True,text=True).stdout.split():
    if not f.endswith(".py"): continue
    b,m=fns(src(B,f)),fns(src(M,f))
    try:h=fns(open(f).read())
    except (FileNotFoundError,SyntaxError) as e: print(f,"MISSING/BROKEN",type(e).__name__);continue
    ch=[n for n in m if m[n]!=b.get(n) and m[n]!=h.get(n)]
    if ch: print(f,ch)
