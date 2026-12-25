"""Instrument a tree: log every executed simple statement that refuses a write as not verified. instr.py ROOT"""
import ast,glob,sys,os
root=sys.argv[1];HOT_S={"write_not_verified","not_verified"};HOT_N={"WRITE_NOT_VERIFIED","WriteNotVerified","NotVerified","_NotVerified","SchematicWriteNotVerified","FootprintWriteNotVerified","_not_verified"}
import re
LISTS={"problems","wrong","mismatches","bad","differences","odd","found","missing","stray"};FN=re.compile("check|verif|proof|staged|compare|mismatch|differ")
def app(s,fn):
    return isinstance(s,ast.Expr) and isinstance(s.value,ast.Call) and isinstance(s.value.func,ast.Attribute) and s.value.func.attr in("append","extend") and isinstance(s.value.func.value,ast.Name) and s.value.func.value.id in LISTS and FN.search(fn or "")
SIMPLE=(ast.Raise,ast.Return,ast.Expr,ast.Assign)
def hot(n):
    for x in ast.walk(n):
        if isinstance(x,ast.Constant) and isinstance(x.value,str) and (x.value in HOT_S or x.value.startswith("write_not_verified:")): return True
        if isinstance(x,ast.Name) and x.id in HOT_N or isinstance(x,ast.Attribute) and x.attr in HOT_N: return True
    return False
sites=[]
class T(ast.NodeTransformer):
    def generic_visit(self,n):
        super().generic_visit(n)
        for field in("body","orelse","finalbody"):
            b=getattr(n,field,None)
            if isinstance(b,list):
                out=[]
                for i,s in enumerate(b):
                    if isinstance(s,SIMPLE) and not(isinstance(s,ast.Expr) and isinstance(s.value,ast.Constant)) and not isinstance(n,(ast.Module,ast.ClassDef)) and (hot(s) or app(s,self.fn.get(s.lineno))):
                        k=f"{self.f}:{s.lineno}";sites.append(f"{k} {self.fn.get(s.lineno,'')} {ast.unparse(s)[:150]}".replace(chr(10)," "))
                        out.append(ast.parse(f"__import__('boardproof._fired',fromlist=['x']).hit({k!r})").body[0])
                    out.append(s)
                setattr(n,field,out)
        return n
for p in sorted(glob.glob(root+"/src/boardproof/**/*.py",recursive=True)):
    if p.endswith("_fired.py"): continue
    s=open(p).read()
    if not re.search("not_?verified|checkpoint",s,re.I) or re.search("verify_board|rung_|autonomy",p): continue
    t=ast.parse(s);v=T();v.f=p.split("src/boardproof/")[1];v.fn={}
    for f in ast.walk(t):
        if isinstance(f,ast.FunctionDef):
            for l in range(f.lineno,f.end_lineno+1): v.fn[l]=f.name
    n=len(sites);t=v.visit(t)
    if len(sites)>n: open(p,"w").write(ast.unparse(ast.fix_missing_locations(t)))
open(root+"/src/boardproof/_fired.py","w").write('''import os
def hit(k):
    with open(os.environ["FIRED_LOG"],"a") as f: f.write(k+"\\t"+os.environ.get("PYTEST_CURRENT_TEST","?")+"\\n")
''')
open(sys.argv[2],"w").write("\n".join(sites)+"\n");print(len(sites))
