import ast,subprocess,sys,re
S="SCRATCH/"
back={re.sub(r"\[.*","",l.strip()) for l in open(S+"back.txt")}
def src(ref,f): return subprocess.run(["git","show",f"{ref}:{f}"],capture_output=True,text=True).stdout
def spans(s):
    L=re.findall(r"[^\n]*\n|[^\n]+$",s);o={}
    for n in ast.parse(s).body:
        if isinstance(n,(ast.FunctionDef,ast.ClassDef)):
            a=min([n.lineno]+[d.lineno for d in n.decorator_list])-1;o[n.name]=(a,n.end_lineno,"".join(L[a:n.end_lineno]))
    return o,L
for f in sys.argv[1:]:
    b,_=spans(src("eeb732aa5c69651ed1c1091594b325a2289d8fce",f));m,L=spans(src("origin/main",f));h,_=spans(src("HEAD",f))
    drop=rep=0
    for n,(a,e,t) in sorted(m.items(),key=lambda x:-x[1][0]):
        if not n.startswith("test") or b.get(n,(0,0,""))[2]!=t or f"{f}::{n}" in back: continue
        if n not in h:
            while a>0 and L[a-1].startswith("#") and not L[a-1].startswith("# ---"): a-=1
            L[a:e]=[];drop+=1
        elif h[n][2]!=t: L[a:e]=[h[n][2]];rep+=1
    s=re.sub(r"\n{4,}","\n\n\n","".join(L)).rstrip("\n")+"\n"
    # helpers nobody uses any more
    while True:
        o,LL=spans(s);gone=[n for n in o if not n.startswith("test") and len(re.findall(rf"\b{re.escape(n)}\b",s))==1 and "fixture" not in o[n][2][:60]
              and subprocess.run(["git","grep","-lw",n,"--","tests"],capture_output=True,text=True).stdout.split() in ([f],[])]
        if not gone: break
        a,e,_=o[gone[0]];LL[a:e]=[];s=re.sub(r"\n{4,}","\n\n\n","".join(LL))
    open(f,"w").write(s);print(f,"dropped",drop,"reduced",rep)
