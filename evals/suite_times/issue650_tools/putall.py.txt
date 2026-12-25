import ast,subprocess,re,sys,collections,os
S="SCRATCH/"
want=collections.defaultdict(list)
for l in open(sys.argv[1]):
    f,n=l.strip().split("::");want[f].append(n)
def spans(s):
    L=re.findall(r"[^\n]*\n|[^\n]+$",s);o=[]
    for n in ast.parse(s).body:
        a=min([n.lineno]+[d.lineno for d in getattr(n,"decorator_list",[])])
        nm=getattr(n,"name",None)
        if nm is None and isinstance(n,ast.Assign) and isinstance(n.targets[0],ast.Name): nm=n.targets[0].id
        while a>1 and L[a-2].startswith("#"): a-=1
        o.append((nm,a-1,n.end_lineno))
    return o,L
new=0
for f,names in want.items():
    m=subprocess.run(["git","show","origin/main:"+f],capture_output=True,text=True).stdout
    if not os.path.exists(f): open(f,"w").write(m);new+=1;print("whole file",f);continue
    s=open(f).read()
    if s==m: continue
    ms,mL=spans(m);order=[x[0] for x in ms]
    for nm in sorted((n for n in names if n in order),key=order.index):
        hs,hL=spans(s);hv={h[0]:h for h in hs if h[0]};i=order.index(nm);_,a,b=ms[i];body=mL[a:b]
        if nm in hv: _,x,y=hv[nm];hL[x:y]=body
        else:
            at=next((hv[p][2] for p in reversed(order[:i]) if p in hv),None) or [h for h in hs if h[0] is None][-1][2]
            hL[at:at]=["\n","\n"]+body
        s="".join(hL)
    s=re.sub(r"(?<=\n)\n{3,}(?=(@|def |class ))","\n\n",s)
    open(f,"w").write(s)
