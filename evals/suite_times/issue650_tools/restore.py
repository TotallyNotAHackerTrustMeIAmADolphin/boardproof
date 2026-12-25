"""restore.py FILE name...: put main's version of these top-level functions back (after the def that preceded them on main and still exists)."""
import ast,subprocess,sys,re
f,names=sys.argv[1],sys.argv[2:]
src=subprocess.run(["git","show","origin/main:"+f],capture_output=True,text=True,check=True).stdout
def spans(s):
    t=ast.parse(s);L=re.findall(r"[^\n]*\n|[^\n]+$",s);out=[]
    for n in t.body:
        a=min([n.lineno]+[d.lineno for d in getattr(n,"decorator_list",[])])
        nm=getattr(n,"name",None)
        if nm is None and isinstance(n,ast.Assign) and isinstance(n.targets[0],ast.Name): nm=n.targets[0].id
        # leading comments
        while a>1 and L[a-2].startswith("#"): a-=1
        out.append((nm,a-1,n.end_lineno))
    return out,L
ms,mL=spans(src)
order=[m[0] for m in ms]
for nm in names:
    hs,hL=spans(open(f).read()); hv={h[0]:h for h in hs if h[0]}
    i=order.index(nm); _,a,b=ms[i]; body=mL[a:b]
    if nm in hv:
        _,x,y=hv[nm]; hL[x:y]=body
    else:
        at=None
        for p in reversed(order[:i]):
            if p in hv: at=hv[p][2];break
        if at is None: at=[h for h in hs if h[0] is None][-1][2]
        isassign=not body[0].lstrip().startswith(("def","@","class","#"))
        hL[at:at]=(["\n"] if isassign else ["\n","\n"])+body
    open(f,"w").writelines(hL)
