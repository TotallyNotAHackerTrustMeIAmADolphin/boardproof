import subprocess,re,ast,collections
S="SCRATCH/"
for _ in range(12):
    o=subprocess.run("ruff check --select F821 --config pyproject.toml --output-format concise --ignore-noqa tests",shell=True,capture_output=True,text=True).stdout
    U=collections.defaultdict(set)
    for f,n in re.findall(r"^(\S+?):\d+:\d+: F821 Undefined name `(\w+)`",o,re.M): U[f].add(n)
    if not U: print("clean");break
    for f,ns in U.items():
        m=subprocess.run(["git","show","origin/main:"+f],capture_output=True,text=True).stdout;t=ast.parse(m)
        for n in sorted(ns):
            done=False
            for x in t.body:
                if isinstance(x,(ast.Import,ast.ImportFrom)):
                    for a in x.names:
                        if (a.asname or a.name.split(".")[0])==n:
                            line=("from %s import "%x.module if isinstance(x,ast.ImportFrom) else "import ")+a.name+(f" as {a.asname}" if a.asname else "")
                            s=open(f).read();k=(re.search(r"^(import|from) (?!__future__)",s,re.M) or re.search(r"(?<=\n)\n",s[s.index("from __future__"):])).start()+(0 if re.search(r"^(import|from) (?!__future__)",s,re.M) else s.index("from __future__")+1)
                            std=isinstance(x,ast.Import) or x.module in("collections","pathlib","typing","types")
                            if not std: k=([q for q in re.finditer(r"^(from|import) [^\n(]*\n",s,re.M)])[-1].end()
                            open(f,"w").write(s[:k]+line+"\n"+s[k:]);done=True
                elif isinstance(x,ast.Assign) and any(isinstance(z,ast.Name) and z.id==n for tt in x.targets for z in ast.walk(tt)):
                    first=next(z.id for z in ast.walk(x.targets[0]) if isinstance(z,ast.Name))
                    if first==n: subprocess.run(["python",S+"restore.py",f,n]);done=True
                    else:
                        seg=ast.get_source_segment(m,x);s=open(f).read();k=([q for q in re.finditer(r"^(from|import) [^\n(]*\n",s,re.M)])[-1].end()
                        open(f,"w").write(s[:k]+"\n"+seg+"\n"+s[k:]);done=True
                elif getattr(x,"name",None)==n: subprocess.run(["python",S+"restore.py",f,n]);done=True
                if done: break
            print(f,n,"ok" if done else "??")
