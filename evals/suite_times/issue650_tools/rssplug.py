import os,pytest
def rss(): return int(open("/proc/self/statm").read().split()[1])*4//1024
@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item,nextitem):
    a=rss();r=yield;b=rss()
    if b-a>25: open("SCRATCH/rss.log","a").write(f"{b-a}\t{b}\t{os.environ.get('PYTEST_XDIST_WORKER')}\t{item.nodeid}\n")
    return r
