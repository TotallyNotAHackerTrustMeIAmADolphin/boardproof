import subprocess,re,ast,os
main=subprocess.run(["git","show","origin/main:tests/ratchets.toml"],capture_output=True,text=True).stdout
head=open("tests/ratchets.toml").read()
B=re.split(r"(?m)^(?=\[\[)",main);H=re.split(r"(?m)^(?=\[\[)",head)
mine=[re.split(r"\n\n",b)[0]+"\n\n" for b in H if "Issue 650: one of about 150" in b]
print(len(mine),"own entries")
def names(p):
    o=set()
    def go(n,pre):
        for c in ast.iter_child_nodes(n):
            if isinstance(c,(ast.FunctionDef,ast.ClassDef,ast.AsyncFunctionDef)): o.add(pre+c.name);go(c,pre+c.name+".")
            else: go(c,pre)
    go(ast.parse(open(p).read()),"");return o
out=[];gone=0
for b in B:
    f=re.search(r'^file = "(.*)"',b,re.M);fn=re.search(r'^function = "(.*)"',b,re.M)
    if b.startswith("[[test_") and f and fn:
        p="tests/"+f[1]
        if not os.path.exists(p) or (fn[1] not in("<module>","") and fn[1] not in names(p)):
            gone+=1
            tail=re.split(r"\n\n",b,maxsplit=1);out.append(tail[1] if len(tail)>1 and tail[1].strip() else "");continue
    if mine and 'function = "test_a_file_that_is_not_json_or_not_utf8_is_incomplete_and_named"' in b: out+=mine;mine=[]
    out.append(b)
print("dropped",gone,"left",len(mine));open("tests/ratchets.toml","w").write("".join(out))
