import sys,glob,re
from datetime import datetime
from collections import Counter
S="SCRATCH/times/"
def load(pat="*"):
    T={}
    for p in glob.glob(S+pat+".out"):
        st={}
        for l in open(p):
            a,_,r=l.rstrip("\n").partition(" ");k,_,t=r.partition(" ")
            try:a=datetime.fromisoformat(a)
            except ValueError: continue
            if k=="START":st[t]=a
            elif k=="END" and t in st:T[t]=(a-st.pop(t)).total_seconds()
    return T
if __name__=="__main__":
    T=load(sys.argv[1]);n=int(sys.argv[2]) if len(sys.argv)>2 else 25
    F=Counter();N=Counter();G=Counter()
    for t,s in T.items():
        f=t.split("::")[0];F[f]+=s;N[f]+=1;G[re.sub(r"\[.*","",t)]+=s
    print(len(T),"tests",round(sum(T.values())),"s summed")
    for f,s in F.most_common(n):print(f"{s:7.1f} {N[f]:4d} {f}")
    if len(sys.argv)>3:
        for f,s in G.most_common(int(sys.argv[3])):print(f"   {s:7.1f} {f}")
