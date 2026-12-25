"""functions whose body (not decorators) differs from main"""
import ast,subprocess,glob
for f in sorted(glob.glob("tests/*.py")):
    m=subprocess.run(["git","show","origin/main:"+f],capture_output=True,text=True).stdout
    if not m or open(f).read()==m: continue
    def g(s): return {n.name:ast.unparse(ast.Module(n.body,[]))+ast.unparse(n.args) for n in ast.walk(ast.parse(s)) if isinstance(n,ast.FunctionDef)}
    a,b=g(m),g(open(f).read());d=[n for n in b if n in a and a[n]!=b[n]];x=[n for n in b if n not in a]
    if d or x: print(f,"DIFF",d,"NEW",x)
