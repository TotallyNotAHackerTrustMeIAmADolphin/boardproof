import ast,glob,subprocess,sys
B={"request","tmp_path","tmp_path_factory","monkeypatch","capsys","capfd","caplog","recwarn","pytester","testdir","self","tmpdir","record_property","worker_id","subtests","cache","capsysbinary","event_loop"}
def top(t):
    o=set()
    for n in ast.walk(t):
        if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)): o.add(n.name)
    for n in t.body:
        if isinstance(n,ast.Assign):
            for x in n.targets:
                for z in ast.walk(x):
                    if isinstance(z,ast.Name): o.add(z.id)
        if isinstance(n,(ast.ImportFrom,ast.Import)): o|={(a.asname or a.name) for a in n.names}
    return o
C=set()
for p in ["tests/conftest.py"]+glob.glob("tests/_*.py"): C|=top(ast.parse(open(p).read()))
CF={n.name for n in ast.walk(ast.parse(open('tests/conftest.py').read())) if isinstance(n,ast.FunctionDef) and any('fixture' in ast.unparse(d) for d in n.decorator_list)}|{(a.asname or a.name) for n in ast.parse(open('tests/conftest.py').read()).body if isinstance(n,ast.ImportFrom) for a in n.names}
need={}
for p in sorted(glob.glob("tests/test_*.py")):
    t=ast.parse(open(p).read());T=top(t);F={n.name for n in ast.walk(t) if isinstance(n,ast.FunctionDef) and any('fixture' in ast.unparse(d) for d in n.decorator_list)}|{(a.asname or a.name) for n in t.body if isinstance(n,(ast.ImportFrom,ast.Import)) for a in n.names}|{z.id for n in t.body if isinstance(n,ast.Assign) for x in n.targets for z in ast.walk(x) if isinstance(z,ast.Name)}|{k.value.value for n in ast.walk(t) if isinstance(n,ast.Call) for k in n.keywords if k.arg=='name' and isinstance(k.value,ast.Constant)}|CF
    for n in ast.walk(t):
        if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and (n.name.startswith("test") or any("fixture" in ast.unparse(d) for d in n.decorator_list)):
            par=" ".join(ast.unparse(d) for d in n.decorator_list)
            for a in n.args.args[:len(n.args.args)-len(n.args.defaults)]:
                if a.arg not in B|F and a.arg not in par: need.setdefault(p,set()).add(a.arg)
for p,v in need.items(): print(p,sorted(v))
