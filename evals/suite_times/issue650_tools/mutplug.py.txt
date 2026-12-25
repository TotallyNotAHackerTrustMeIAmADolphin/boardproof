import json,os,pytest
M=json.load(open(os.environ["MUT_MAP"]))
@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item): os.environ["MUT"]=M[item.nodeid]
def pytest_runtest_logreport(report):
    if report.when=="call" and os.environ.get("PYTEST_XDIST_WORKER"):
        open(os.environ["MUT_OUT"],"a").write(M[report.nodeid]+"\t"+report.outcome+"\t"+report.nodeid+"\n")
    elif report.when=="setup" and report.failed and os.environ.get("PYTEST_XDIST_WORKER"): open(os.environ["MUT_OUT"],"a").write(M[report.nodeid]+"\tsetup-failed\t"+report.nodeid+"\n")
