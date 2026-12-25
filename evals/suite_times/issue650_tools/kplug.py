import os,subprocess,time,json,collections,pytest
D=collections.defaultdict(lambda:[0,0.0]);R=subprocess.run
def run(*a,**k):
    v=a[0] if a else k.get("args");t=time.time()
    try: return R(*a,**k)
    finally:
        x=[str(i) for i in v] if isinstance(v,(list,tuple)) else [str(v)]
        n=os.path.basename(x[0]);n=" ".join([n]+[i for i in x[1:4] if not i.startswith("-") and "/" not in i][:3]) if "kicad-cli" in n else "python/pcbnew" if "python" in n else "other"
        D[n][0]+=1;D[n][1]+=time.time()-t
def pytest_configure(config): subprocess.run=run
def pytest_sessionfinish(session):
    w=os.environ.get("PYTEST_XDIST_WORKER")
    if w: open(f"SCRATCH/kinds.{w}.json","w").write(json.dumps(D))
