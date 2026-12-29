# How the figures of issue 785 were counted

Run from the repository root of commit `870e129f559aa5272733d8e48d51492b63b952bb` (full history: `git fetch --unshallow` in a shallow clone), with the
scripts below saved in a folder `t785-out/` (delete it afterwards) and in this order:

```
.venv/bin/python t785-out/reg.py
.venv/bin/python t785-out/dates.py
.venv/bin/python t785-out/modules.py > t785-out/modules.csv
.venv/bin/python t785-out/toolmods.py
.venv/bin/python t785-out/usage.py    # needs docs/research-785-tools.csv
.venv/bin/python t785-out/dead.py
.venv/bin/python t785-out/others.py  # who else names what is suggested for removal or waiting
```

`t785-out/table3.csv` is the module table. The columns of the tool table that are judgements are only in the CSV.

## reg.py

```python
import asyncio, json
from collections import Counter
from boardproof import server
from boardproof.toolsets import registry as R
made = []
class Capture(R.ToolsetRegistry):
    def __init__(self, mcp):
        super().__init__(mcp); made.append((self, mcp))
server.ToolsetRegistry = Capture
server.build_server()
reg, mcp = made[0]
core = {t.name for t in asyncio.run(mcp.list_tools())}
for name in [t["name"] for t in reg.list_toolsets()]:
    reg.load_toolset(name)
listed = asyncio.run(mcp.list_tools())
out = [{"tool": t.name, "toolset": "core" if t.name in core else reg.toolset_of(t.name),
        "desc": t.description or "",
        "ro": bool(t.annotations and t.annotations.read_only_hint)} for t in listed]
# project is loaded at build time: name its tools by toolset, not as core
for r in out:
    if r["toolset"] == "core" and reg.toolset_of(r["tool"]) != "core":
        r["toolset"] = reg.toolset_of(r["tool"])
json.dump(out, open("t785-out/reg.json", "w"), indent=1)
print(len(out), Counter(r["toolset"] for r in out))
```

## dates.py

```python
import json, subprocess
reg=json.load(open('t785-out/reg.json'))
out={}
for r in reg:
    n=r['tool']
    pat=r'(def |name=["\x27])'+n+r'\b' if not n.startswith('copilot_') else r'["\x27]'+n+r'["\x27]'
    log=subprocess.run(['git','log','870e129','--reverse','--format=%as %h','-G',pat,'--','src/boardproof/toolsets','src/boardproof/server.py','src/kicad_mcp/toolsets','src/kicad_mcp/server.py'],capture_output=True,text=True,check=True).stdout.split('\n')
    out[n]=log[0]
json.dump(out,open('t785-out/dates.json','w'))
print(sum(1 for v in out.values() if not v), [n for n,v in out.items() if not v])
from collections import Counter
print(sorted(Counter(v.split()[0] for v in out.values() if v).items())[:10])
```

## modules.py

```python
import ast, csv, json, re, subprocess, sys
from pathlib import Path
ROOT = Path('src/boardproof')
files = sorted(p for p in ROOT.rglob('*.py'))
def mod(p):
    parts = list(p.with_suffix('').parts[1:])
    if parts[-1] == '__init__': parts.pop()
    return '.'.join(parts)
mods = {mod(p): p for p in files}
trees = {m: ast.parse(p.read_text()) for m, p in mods.items()}
def imports(m, tree):
    pkg = m.split('.') if mods[m].name == '__init__.py' else m.split('.')[:-1]
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            base = n.module or ''
            if n.level:
                base = '.'.join(pkg[:len(pkg) - n.level + 1] + ([base] if base else []))
            subs = {f'{base}.{a.name}' for a in n.names}
            out |= subs | (set() if all(x in mods for x in subs) else {base})
    return {o for o in out if o in mods and o != m}
imp = {m: imports(m, t) for m, t in trees.items()}
users = {m: sorted(k for k, v in imp.items() if m in v) for m in mods}
def longest(tree):
    best = (0, '')
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            best = max(best, (n.end_lineno - n.lineno + 1, n.name))
    return best
FIX = re.compile(r'\b(fix(es|ed)?|repairs?|repaired|bug|wrong(ly)?|crash(es|ed)?)\b', re.I)
TICKET = re.compile(r'(?:ticket|issue|closes|#)[ -]*#?(\d+)', re.I)
def history(path):
    old = str(path).replace('src/boardproof', 'src/kicad_mcp')
    log = subprocess.run(['git', 'log', '870e129', '--format=%h%x00%s%x00%b%x01', '--', str(path), old],
                         capture_output=True, text=True, check=True).stdout
    commits = [c.strip().split('\0') for c in log.split('\x01') if c.strip()]
    fixes = set()
    for h, s, *_ in commits:
        if FIX.search(s):
            m = TICKET.search(s)
            fixes.add(m.group(1) if m else h)
    return len(commits), len(fixes)
rows = []
for m, p in mods.items():
    n, name = longest(trees[m])
    c, f = history(p)
    rows.append({'module': m or '__init__', 'lines': len(p.read_text().splitlines()), 'longest_function': name,
                 'longest_lines': n, 'imported_by': len(users[m]), 'commits': c, 'fix_tickets': f})
w = csv.DictWriter(sys.stdout, fieldnames=list(rows[0]), lineterminator='\n'); w.writeheader(); w.writerows(rows)
json.dump({m: sorted(v) for m, v in imp.items()}, open('t785-out/imports.json', 'w'))
```

## toolmods.py

```python
import ast, json
from pathlib import Path
reg=json.load(open('t785-out/reg.json'))
imp=json.load(open('t785-out/imports.json'))
files=[*Path('src/boardproof/toolsets').glob('*.py'), Path('src/boardproof/server.py')]
tools={}
def aliases(nodes):
    out={}
    for n in nodes:
        if isinstance(n, ast.ImportFrom) and (n.module or '').startswith('boardproof'):
            for a in n.names:
                full=f'{n.module}.{a.name}'
                out[a.asname or a.name]=full if full in imp else n.module
        elif isinstance(n, ast.Import):
            for a in n.names:
                if a.name.startswith('boardproof'): out[a.asname or a.name.split('.')[0]]=a.name
    return out
for f in files:
    mod='boardproof.'+('toolsets.' if f.parent.name=='toolsets' else '')+f.stem
    t=ast.parse(f.read_text())
    al=aliases(ast.walk(t))
    funcs={}
    for n in ast.walk(t):
        if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)): funcs.setdefault(n.name,[]).append(n)
    globals_={}   # module-level constants referring to modules are rare and ignored
    for r in reg:
        name=r['tool']
        start=funcs.get(name) or funcs.get('_'+name)
        if not start: continue
        seen=set(); stack=[start[0]]; mods=set(); lines=0
        while stack:
            fn=stack.pop()
            if id(fn) in seen: continue
            seen.add(id(fn)); lines+=fn.end_lineno-fn.lineno+1
            for n in ast.walk(fn):
                if isinstance(n,ast.Name):
                    if n.id in al: mods.add(al[n.id])
                    elif n.id in funcs and n.id not in ('build',) and not any(n.id==x['tool'] for x in reg if x['tool']!=name):
                        stack.extend(funcs[n.id])
        tools[name]={'file':mod,'mods':sorted(mods),'funcs':sorted(seen and [] ), 'spans':[]}
        tools[name]['spans']=[]
        # helper spans, for the line count
        sp=[]
        stack=[start[0]]; seen=set()
        while stack:
            fn=stack.pop()
            if id(fn) in seen: continue
            seen.add(id(fn)); sp.append((str(f),fn.lineno,fn.end_lineno))
            for n in ast.walk(fn):
                if isinstance(n,ast.Name) and n.id not in al and n.id in funcs and n.id!='build' and not any(n.id==x['tool'] for x in reg if x['tool']!=name):
                    stack.extend(funcs[n.id])
        tools[name]['spans']=sp
missing=[r['tool'] for r in reg if r['tool'] not in tools]
print('unmapped',missing)
json.dump(tools,open('t785-out/toolmods.json','w'))
```

## usage.py

```python
import csv, json
T='t785-out/'
tm=json.load(open(T+'toolmods.json')); imp=json.load(open(T+'imports.json'))
sugg={r['tool']:r['suggestion'] for r in csv.DictReader(open('docs/research-785-tools.csv'))}
def closure(start):
    seen=set(); st=list(start)
    while st:
        m=st.pop()
        if m in seen: continue
        seen.add(m)
        if m.startswith('boardproof.toolsets') or m=='boardproof.server': continue
        st.extend(imp.get(m,[]))
    return seen
reach={n:closure(tm[n]['mods'])|{tm[n]['file']} for n in sugg}
rows=list(csv.DictReader(open(T+'modules.csv')))
for row in rows:
    users=[n for n in reach if row['module'] in reach[n]]
    row['tools_reaching']=len(users)
    row['only_remove_or_wait']=('yes' if all(sugg[n] in ('remove','wait for KiCad 11') for n in users) else 'no') if users else 'no tool reaches it'
w=csv.DictWriter(open(T+'table3.csv','w'),fieldnames=list(rows[0]),lineterminator='\n'); w.writeheader(); w.writerows(rows)
lines={r['module']:int(r['lines']) for r in rows}
for g in ('remove','wait for KiCad 11','merge','795'):
    if g=='795':
        ts=[r['tool'] for r in csv.DictReader(open('docs/research-785-tools.csv')) if r['795']]
    else:
        ts=[n for n,s in sugg.items() if (s.startswith('merge') if g=='merge' else s==g)]
    others=set().union(*(reach[n] for n in sugg if n not in ts))
    excl=set().union(*(reach[n] for n in ts))-others
    keep={tuple(s) for n in sugg if n not in ts for s in tm[n]['spans']}
    covered=set()
    for f,a,b in {tuple(s) for n in ts for s in tm[n]['spans']}-keep:
        if 'boardproof.'+f[len('src/boardproof/'):-3].replace('/','.') not in excl:
            covered|={(f,i) for i in range(a,b+1)}
    print(g,len(ts),'modules only they reach:',sorted(excl),sum(lines.get(m,0) for m in excl),'lines; tool functions elsewhere:',len(covered))
```

## dead.py

```python
import ast, re
from pathlib import Path
files=list(Path('src').rglob('*.py'))
corpus={p:p.read_text() for d in ('src','scripts','tests','evals') for p in Path(d).rglob('*.py')}
words={}
for p,t in corpus.items():
    for w in re.findall(r'[A-Za-z_]\w*',t): words.setdefault(w,[]).append(p)
for p in files:
    for n in ast.parse(corpus[p]).body:
        if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):
            u=words.get(n.name,[])
            if len(u)==1: print('once',p,n.name,n.end_lineno-n.lineno+1)
            elif sum(1 for x in u if x.parts[0]=='src')==1: print('once in src',p,n.name,n.end_lineno-n.lineno+1)
```

## others.py

```python
import re, subprocess
GROUPS = {
 'simulation': (r'export_spice_netlist|run_spice_simulation|_ngspice|toolsets\.simulation|toolsets import .*simulation|simulation_toolset',
                {'src/boardproof/toolsets/simulation.py'}),
 'copilot': (r'copilot_[a-z_]+|toolsets\.copilot|import copilot|ipc\.(adapter|connection|sch_wire)|from boardproof\.ipc\b|copilot as ',
             {'src/boardproof/toolsets/copilot.py','src/boardproof/ipc/adapter.py','src/boardproof/ipc/connection.py','src/boardproof/ipc/sch_wire.py'}),
 'compare_board_revisions': (r'compare_board_revisions|board_diff', {'src/boardproof/board_diff.py'}),
 'panelize_board': (r'panelize_board', set()),
 'get_unrouted_nets': (r'get_unrouted_nets', set()),
 'component pair': (r'(propose|confirm)_component_match', set()),
}
for g, (pat, own) in GROUPS.items():
    out = subprocess.run(['git', 'grep', '-lE', pat, '870e129', '--', 'src', 'tests', 'scripts', 'evals/*.py', 'evals/*.xml'],
                         capture_output=True, text=True).stdout.split()
    files = [f.split(':', 1)[1] for f in out]
    print(g, len(files), ' '.join(f for f in files if f not in own))
```
