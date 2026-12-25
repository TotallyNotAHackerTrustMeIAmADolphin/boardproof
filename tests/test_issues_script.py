"""Publish-prep ticket 03a, part C: `scripts/issues.py`, the helper that wraps the GitHub REST API.

No test touches GitHub: a fake `gh` (a small Python script placed first on PATH in a tmp dir)
understands only `gh api -X METHOD <path> [--input -]`, records method, path and the JSON body,
and returns canned REST responses. Any other gh subcommand (the GraphQL porcelain) fails the test. Planted values are assembled at run time from
fragments, so this file holds no complete home path and no real name.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("issues_script", ROOT / "scripts" / "issues.py")
issues = importlib.util.module_from_spec(_spec)
sys.modules["issues_script"] = issues
_spec.loader.exec_module(issues)

SYNTHETIC_NAME = "Zebra" + "Quux"
PLANTED_PATH = "C:" + "\\Users\\" + "alice" + "\\Documents\\x"

FAKE_GH = r'''
import json, os, sys
state = os.environ["FAKE_GH_DIR"]
argv = sys.argv[1:]
stdin = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
if argv[:1] != ["api"]:
    sys.stderr.write("fake gh: only `gh api` is allowed, got %r\n" % argv)
    sys.exit(9)
method = argv[argv.index("-X") + 1]
path = argv[-1] if "--input" not in argv else argv[-3]
payload = json.loads(stdin) if "--input" in argv else None
assert "--input" not in argv or argv[argv.index("--input") + 1] == "-"
with open(os.path.join(state, "calls.jsonl"), "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": argv, "method": method, "path": path, "payload": payload}) + "\n")
root = "repos/example/repo"
assert path == root or path.startswith(root + "/") or path.startswith(root + "?"), path
rest, _, query = path[len(root):].lstrip("/").partition("?")
q = dict(p.split("=", 1) for p in query.split("&") if p)
page, per = int(q.get("page", 1)), int(q.get("per_page", 30))
fail = os.environ.get("FAKE_GH_FAIL")
if fail and fail in (method + " " + rest):
    sys.stderr.write(os.environ.get("FAKE_GH_FAIL_TEXT", "HTTP 500: boom") + "\n")
    sys.exit(1)

def paged(items):
    print(json.dumps(items[(page - 1) * per: page * per]))

if rest == "":
    if os.environ.get("FAKE_GH_REPO_DOWN"):
        sys.stderr.write("gh: Not Found (HTTP 404)\n")
        sys.exit(1)
    print("{}")
elif method == "POST" and rest == "issues" and "FAKE_GH_POST_ISSUES" in os.environ:
    print(os.environ["FAKE_GH_POST_ISSUES"])
elif method == "POST" and rest == "issues":
    counter = os.path.join(state, "counter")
    n = int(open(counter).read()) + 1 if os.path.exists(counter) else 1
    open(counter, "w").write(str(n))
    print(json.dumps({"number": n, "html_url": "https://github.com/example/repo/issues/%d" % n}))
elif method == "POST" and rest.endswith("/comments"):
    print(json.dumps({"html_url": "https://github.com/example/repo/issues/1#c1"}))
elif method == "PATCH" and rest.startswith("issues/"):
    print(json.dumps({"state": "closed"}))
elif rest == "labels" and method == "GET":
    names = os.environ.get("FAKE_GH_LABELS") or json.dumps(
        [{"name": n} for n in "map build research decision task critical parked needs-owner".split()])
    if "FAKE_GH_LABELS_RAW" in os.environ:
        print(os.environ["FAKE_GH_LABELS_RAW"])
    else:
        paged(json.loads(names))
elif rest.startswith("labels/") and method == "PATCH":
    if os.environ.get("FAKE_GH_LABELS_NEW"):
        sys.stderr.write("gh: Not Found (HTTP 404)\n")
        sys.exit(1)
    print("{}")
elif rest == "labels" and method == "POST":
    print("{}")
elif rest == "issues" and method == "GET" and "FAKE_GH_LIST_RAW" in os.environ:
    print(os.environ["FAKE_GH_LIST_RAW"])
elif rest == "issues" and method == "GET":
    total = int(os.environ.get("FAKE_GH_LIST_COUNT", "1"))
    items = [{"number": i, "title": "T%d" % i, "state": "open", "labels": [{"name": "build"}]}
             for i in range(1, total + 1)]
    items.insert(1 if total > 1 else 0, {"number": 900, "title": "A PR", "state": "open",
                 "labels": [], "pull_request": {"url": "x"}})
    paged(items)
elif rest.startswith("issues/") and rest.endswith("/comments") and method == "GET":
    total = int(os.environ.get("FAKE_GH_COMMENTS", "2"))
    paged([{"user": {"login": "u%d" % i}, "created_at": "2026-12-16T00:00:%02dZ" % (i % 60),
            "body": "comment body %d" % i} for i in range(1, total + 1)])
elif rest.startswith("issues/") and method == "GET":
    number = int(rest.split("/")[1])
    extra = {"pull_request": {"url": "x"}} if number == 900 else {}
    print(json.dumps({**extra, "number": number, "title": "Canned title", "state": "open",
                      "html_url": "https://github.com/example/repo/issues/12",
                      "labels": [{"name": "build"}, {"name": "critical"}],
                      "body": "Canned body \u00e4 line\nsecond line\n"}))
else:
    sys.stderr.write("fake gh: unhandled %s %s\n" % (method, path))
    sys.exit(9)
'''


@pytest.fixture()
def fake_gh(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    (bin_dir / "fake_gh.py").write_text(FAKE_GH, encoding="utf-8")
    if os.name == "nt":
        (bin_dir / "gh.cmd").write_text(
            f'@"{sys.executable}" "%~dp0fake_gh.py" %*\r\n', encoding="utf-8"
        )
    else:
        gh = bin_dir / "gh"
        gh.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$(dirname "$0")/fake_gh.py" "$@"\n')
        gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("FAKE_GH_DIR", str(state))
    for name in ("FAKE_GH_REPO_DOWN", "FAKE_GH_FAIL", "FAKE_GH_LABELS", "FAKE_GH_LABELS_NEW",
                 "FAKE_GH_LIST_COUNT", "FAKE_GH_COMMENTS", "FAKE_GH_FAIL_TEXT", "FAKE_GH_POST_ISSUES",
                 "FAKE_GH_LABELS_RAW", "FAKE_GH_LIST_RAW"):
        monkeypatch.delenv(name, raising=False)
    forbidden = tmp_path / "default-forbidden.txt"
    forbidden.write_text("NoSuchNameAnywhere" + "Zz\n", encoding="utf-8")
    monkeypatch.setenv("BOARDPROOF_FORBIDDEN_FILE", str(forbidden))
    monkeypatch.setenv("BOARDPROOF_REPO", "example/repo")
    monkeypatch.delenv("BOARDPROOF_ALLOW_UNCHECKED", raising=False)

    def calls():
        log = state / "calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    return calls


def _write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _forbidden(tmp_path, monkeypatch):
    path = _write(tmp_path, "forbidden.txt", SYNTHETIC_NAME + "\n")
    monkeypatch.setenv("BOARDPROOF_FORBIDDEN_FILE", str(path))


def _writes(calls):
    """Every request that is not a read."""
    return [c for c in calls() if c["method"] != "GET"]


def _pick(calls, method, path):
    return [c for c in calls() if c["method"] == method and c["path"] == f"repos/example/repo/{path}"]


def test_create_sends_title_labels_body_and_blocked_by(fake_gh, tmp_path, capsys):
    body = _write(tmp_path, "b.md", "Question and acceptance list.\n")
    code = issues.main(["create", "--title", "Do the thing", "--body-file", str(body),
                        "--label", "build", "--label", "critical",
                        "--blocked-by", "3", "--blocked-by", "5"])
    assert code == 0
    create = _pick(fake_gh, "POST", "issues")
    assert len(create) == 1
    sent = create[0]["payload"]
    assert sent["title"] == "Do the thing"
    assert sent["labels"] == ["build", "critical"]
    assert "Question and acceptance list." in sent["body"]
    assert "Blocked by #3" in sent["body"] and "Blocked by #5" in sent["body"]
    assert "/issues/1" in capsys.readouterr().out


def test_every_request_is_a_rest_call_through_gh_api(fake_gh, tmp_path):
    body = _write(tmp_path, "b.md", "x\n")
    assert issues.main(["create", "--title", "t", "--body-file", str(body), "--label", "build"]) == 0
    assert issues.main(["comment", "3", "--body-file", str(body)]) == 0
    assert issues.main(["close", "3"]) == 0
    assert issues.main(["list"]) == 0
    assert issues.main(["show", "3"]) == 0
    assert issues.main(["label-sync"]) == 0
    assert fake_gh()
    for c in fake_gh():
        assert c["argv"][0] == "api" and c["path"].startswith("repos/example/repo")
        assert "graphql" not in " ".join(c["argv"]).lower()
        # a body never rides on the command line
        assert "--field" not in c["argv"] and "-f" not in c["argv"] and "-F" not in c["argv"]
        if c["payload"] is not None:
            assert c["argv"][-2:] == ["--input", "-"] or c["argv"][-3:-1] == ["--input", "-"]


def test_special_characters_and_long_bodies_arrive_intact(fake_gh, tmp_path):
    text = "q: \"quoted\" \\ back ' tick `code` \u00e4\u00f6 \U0001f600\n" + ("long line " * 5000) + "\n- [ ] x\n"
    body = _write(tmp_path, "b.md", text)
    assert issues.main(["create", "--title", "Tit\"le \u00e4", "--body-file", str(body)]) == 0
    sent = _pick(fake_gh, "POST", "issues")[0]["payload"]
    assert sent["body"] == text and sent["title"] == "Tit\"le \u00e4"


def test_comment_posts_json_body(fake_gh, tmp_path):
    body = _write(tmp_path, "c.md", "Answer: done at sha abc1234.\n")
    assert issues.main(["comment", "12", "--body-file", str(body)]) == 0
    sent = _pick(fake_gh, "POST", "issues/12/comments")
    assert [c["payload"] for c in sent] == [{"body": "Answer: done at sha abc1234.\n"}]


def test_close_with_comment_comments_first_then_closes(fake_gh, tmp_path):
    body = _write(tmp_path, "c.md", "Closing note.\n")
    assert issues.main(["close", "12", "--comment-file", str(body)]) == 0
    assert [(c["method"], c["path"]) for c in _writes(fake_gh)] == [
        ("POST", "repos/example/repo/issues/12/comments"), ("PATCH", "repos/example/repo/issues/12")]
    assert _writes(fake_gh)[1]["payload"] == {"state": "closed", "state_reason": "completed"}


def test_close_without_comment_only_patches(fake_gh):
    assert issues.main(["close", "13"]) == 0
    assert [(c["method"], c["path"]) for c in _writes(fake_gh)] == [
        ("PATCH", "repos/example/repo/issues/13")]


def test_failed_comment_stops_close_and_exits_1(fake_gh, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_GH_FAIL", "POST issues/12/comments")
    body = _write(tmp_path, "c.md", "Closing note.\n")
    assert issues.main(["close", "12", "--comment-file", str(body)]) == 1
    assert "boom" in capsys.readouterr().err
    assert _pick(fake_gh, "PATCH", "issues/12") == []


def test_gh_failure_is_exit_1(fake_gh, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_GH_FAIL", "POST issues")
    body = _write(tmp_path, "c.md", "x\n")
    assert issues.main(["create", "--title", "t", "--body-file", str(body)]) == 1
    monkeypatch.setenv("FAKE_GH_FAIL", "GET issues/5")
    assert issues.main(["show", "5"]) == 1


def test_list_filters_and_drops_pull_requests(fake_gh, capsys):
    assert issues.main(["list", "--label", "build", "--state", "closed"]) == 0
    out = capsys.readouterr().out
    assert "#900" not in out and "A PR" not in out
    assert "#1\topen\tbuild\tT1" in out
    listing = next(c for c in fake_gh() if c["path"].startswith("repos/example/repo/issues?"))
    assert "state=closed" in listing["path"] and "labels=build" in listing["path"]


def test_list_label_is_url_encoded(fake_gh):
    assert issues.main(["list", "--label", "needs owner&x=1"]) == 0
    listing = next(c for c in fake_gh() if c["path"].startswith("repos/example/repo/issues?"))
    assert "labels=needs%20owner%26x%3D1" in listing["path"]


def test_list_pages_through_and_caps_at_200_non_pr_items(fake_gh, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_GH_LIST_COUNT", "250")
    assert issues.main(["list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 200 and "#900" not in "".join(lines)
    pages = [c["path"] for c in fake_gh() if "/issues?" in c["path"]]
    assert any("page=2" in p for p in pages) and all("per_page=100" in p for p in pages)


def test_show_prints_issue_and_every_comment_across_pages(fake_gh, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_GH_COMMENTS", "230")
    assert issues.main(["show", "12"]) == 0
    out = capsys.readouterr().out
    assert "#12 Canned title" in out and "state: open" in out and "labels: build, critical" in out
    assert "Canned body \u00e4 line\nsecond line" in out
    for i in (1, 100, 101, 230):
        assert f"comment body {i}\n" in out + "\n"
    assert out.count("--- comment ") == 230
    paths = [c["path"] for c in fake_gh() if c["path"].endswith(tuple(f"page={n}" for n in (1, 2, 3)))
             and "/comments?" in c["path"]]
    assert len(paths) == 3 and all("per_page=100" in p for p in paths)
    assert "--paginate" not in " ".join(" ".join(c["argv"]) for c in fake_gh())


def test_show_with_exactly_100_comments_asks_for_the_next_page(fake_gh, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_GH_COMMENTS", "100")
    assert issues.main(["show", "12"]) == 0
    assert capsys.readouterr().out.count("--- comment ") == 100
    assert any("/comments?" in c["path"] and "page=2" in c["path"] for c in fake_gh())


def test_show_with_no_comments(fake_gh, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_GH_COMMENTS", "0")
    assert issues.main(["show", "12"]) == 0
    assert "--- comment" not in capsys.readouterr().out


def test_label_sync_updates_every_label(fake_gh):
    assert issues.main(["label-sync"]) == 0
    patched = [c for c in fake_gh() if c["method"] == "PATCH"]
    assert [c["path"].rsplit("/", 1)[1] for c in patched] == [name for name, _, _ in issues.LABELS]
    assert {"map", "build", "research", "decision", "task", "critical", "parked",
            "needs-owner"} <= {c["path"].rsplit("/", 1)[1] for c in patched}
    assert all(set(c["payload"]) == {"color", "description"} for c in patched)
    assert [c for c in fake_gh() if c["method"] == "POST"] == []


def test_label_sync_creates_a_label_that_does_not_exist_yet(fake_gh, monkeypatch):
    monkeypatch.setenv("FAKE_GH_LABELS_NEW", "1")
    assert issues.main(["label-sync"]) == 0
    created = [c["payload"]["name"] for c in fake_gh() if c["method"] == "POST"]
    assert created == [name for name, _, _ in issues.LABELS]


def test_label_sync_stops_on_a_real_failure(fake_gh, monkeypatch):
    monkeypatch.setenv("FAKE_GH_FAIL", "PATCH labels/build")
    assert issues.main(["label-sync"]) == 1
    assert [c for c in fake_gh() if c["method"] == "POST"] == []


@pytest.mark.parametrize("where", ["title", "body", "comment", "close-comment"])
def test_refuses_forbidden_name_with_exit_2_and_sends_nothing(fake_gh, tmp_path, monkeypatch, where):
    _forbidden(tmp_path, monkeypatch)
    dirty = f"has {SYNTHETIC_NAME} in it"
    clean = "clean text"
    f = _write(tmp_path, "f.md", dirty if where != "title" else clean)
    if where == "title":
        argv = ["create", "--title", dirty, "--body-file", str(f)]
    elif where == "body":
        argv = ["create", "--title", "ok", "--body-file", str(f)]
    elif where == "comment":
        argv = ["comment", "4", "--body-file", str(f)]
    else:
        argv = ["close", "4", "--comment-file", str(f)]
    assert issues.main(argv) == 2
    assert _writes(fake_gh) == []


def test_refuses_machine_path_without_forbidden_file(fake_gh, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("BOARDPROOF_FORBIDDEN_FILE")
    monkeypatch.setenv("BOARDPROOF_ALLOW_UNCHECKED", "1")
    f = _write(tmp_path, "p.md", f"see {PLANTED_PATH}\n")
    assert issues.main(["create", "--title", "ok", "--body-file", str(f)]) == 2
    err = capsys.readouterr().err
    assert "windows-home-path" in err
    assert PLANTED_PATH not in err
    assert _writes(fake_gh) == []


def test_refuses_label_with_forbidden_name(fake_gh, tmp_path, monkeypatch):
    _forbidden(tmp_path, monkeypatch)
    f = _write(tmp_path, "f.md", "clean")
    assert issues.main(["create", "--title", "ok", "--body-file", str(f),
                        "--label", SYNTHETIC_NAME]) == 2
    assert _writes(fake_gh) == []


def test_unreadable_forbidden_file_refuses(fake_gh, tmp_path, monkeypatch):
    monkeypatch.setenv("BOARDPROOF_FORBIDDEN_FILE", str(tmp_path / "missing.txt"))
    f = _write(tmp_path, "f.md", "clean")
    assert issues.main(["create", "--title", "ok", "--body-file", str(f)]) == 2
    assert _writes(fake_gh) == []


def test_unreachable_repository_is_said_plainly(fake_gh, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_GH_REPO_DOWN", "1")
    f = _write(tmp_path, "f.md", "clean")
    for argv in (["create", "--title", "ok", "--body-file", str(f)], ["show", "1"],
                 ["list"], ["label-sync"]):
        assert issues.main(argv) == 3
        assert "repository is not reachable" in capsys.readouterr().err
    assert [c for c in fake_gh() if c["path"] != "repos/example/repo"] == []


def test_missing_gh_is_said_plainly(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("BOARDPROOF_REPO", "example/repo")
    assert issues.main(["show", "1"]) == 3
    assert "gh" in capsys.readouterr().err


def test_repo_option_is_passed_on(fake_gh, monkeypatch):
    monkeypatch.delenv("BOARDPROOF_REPO")
    assert issues.main(["--repo", "example/repo", "show", "2"]) == 0
    calls = fake_gh()
    assert calls[0]["path"] == "repos/example/repo" and calls[0]["method"] == "GET"
    assert all(c["path"].startswith("repos/example/repo") for c in calls)


@pytest.mark.parametrize("bad", ["example", "a/b/c", "a b/c", "../x/y", "a/b?x=1", "/a/b"])
def test_malformed_repo_is_refused_before_any_request(fake_gh, monkeypatch, capsys, bad):
    monkeypatch.delenv("BOARDPROOF_REPO")
    assert issues.main(["--repo", bad, "show", "2"]) == 2
    assert "OWNER/NAME" in capsys.readouterr().err
    assert fake_gh() == []


BATCH_A = """Id: build-111
Title: Pin the first thing
Labels: build, critical
Blocked by: build-112

Formerly build ticket 111.

Acceptance: a, b.
"""
BATCH_B = """Id: build-112
Title: Base thing
Labels: build

Formerly build ticket 112.
"""
BATCH_MAP = """Id: map-1
Title: Map of rung 1
Labels: map

Formerly a map.

- [ ] #ref:build-111
- [ ] #ref:build-112

After #ref:build-112. Then (#ref:build-111).
"""


def _batch_dir(tmp_path):
    d = tmp_path / "batch"
    d.mkdir()
    _write(d, "a.md", BATCH_A)
    _write(d, "b.md", BATCH_B)
    _write(d, "map-1.md", BATCH_MAP)
    return d


def test_create_batch_orders_by_dependency_and_rewrites_ids(fake_gh, tmp_path, capsys):
    d = _batch_dir(tmp_path)
    assert issues.main(["create-batch", str(d)]) == 0
    creates = _pick(fake_gh, "POST", "issues")
    titles = [c["payload"]["title"] for c in creates]
    assert titles == ["Base thing", "Pin the first thing", "Map of rung 1"]
    assert "Blocked by #1" in creates[1]["payload"]["body"]
    assert "build-112" not in creates[1]["payload"]["body"]
    assert "- [ ] #2" in creates[2]["payload"]["body"] and "- [ ] #1" in creates[2]["payload"]["body"]
    assert "#ref:" not in creates[2]["payload"]["body"]
    assert "After #1. Then (#2)." in creates[2]["payload"]["body"]
    assert "build-111 -> #2" in capsys.readouterr().out


def test_create_batch_is_all_or_nothing_on_a_hit(fake_gh, tmp_path, monkeypatch):
    _forbidden(tmp_path, monkeypatch)
    d = _batch_dir(tmp_path)
    _write(d, "b.md", BATCH_B + f"\nmentions {SYNTHETIC_NAME}\n")
    assert issues.main(["create-batch", str(d)]) == 2
    assert _writes(fake_gh) == []


def test_create_batch_cycle_and_unknown_reference_refuse(fake_gh, tmp_path):
    d = _batch_dir(tmp_path)
    _write(d, "b.md", BATCH_B.replace("Labels: build", "Labels: build\nBlocked by: build-111"))
    assert issues.main(["create-batch", str(d)]) == 2
    d2 = tmp_path / "batch2"
    d2.mkdir()
    _write(d2, "a.md", BATCH_A)
    assert issues.main(["create-batch", str(d2)]) == 2
    assert _writes(fake_gh) == []


def test_create_batch_dry_run_sends_nothing(fake_gh, tmp_path, capsys):
    d = _batch_dir(tmp_path)
    assert issues.main(["create-batch", str(d), "--dry-run"]) == 0
    assert _writes(fake_gh) == []
    assert "Base thing" in capsys.readouterr().out


def test_script_runs_as_a_process_and_refuses(fake_gh, tmp_path, monkeypatch):
    import subprocess

    f = _write(tmp_path, "p.md", f"see {PLANTED_PATH}\n")
    done = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "issues.py"), "create", "--title", "ok",
         "--body-file", str(f)], capture_output=True, text=True, env=os.environ.copy())
    assert done.returncode == 2
    assert _writes(fake_gh) == []


WRITING = [
    lambda f: ["create", "--title", "ok", "--body-file", f],
    lambda f: ["comment", "4", "--body-file", f],
    lambda f: ["close", "4", "--comment-file", f],
    lambda f: ["close", "4"],
    lambda f: ["create-batch", str(Path(f).parent / "batch")],
]


@pytest.mark.parametrize("index", range(len(WRITING)))
def test_unset_forbidden_file_refuses_every_writing_command(fake_gh, tmp_path, monkeypatch, capsys, index):
    """Absent pattern file means the identity check was not done, which is not a pass."""
    _batch_dir(tmp_path)
    f = _write(tmp_path, "f.md", "clean")
    monkeypatch.delenv("BOARDPROOF_FORBIDDEN_FILE")
    assert issues.main(WRITING[index](str(f))) == 2
    assert "BOARDPROOF_FORBIDDEN_FILE" in capsys.readouterr().err
    assert _writes(fake_gh) == []


@pytest.mark.parametrize("how", ["flag", "env"])
def test_explicit_opt_out_warns_loudly_and_proceeds(fake_gh, tmp_path, monkeypatch, capsys, how):
    monkeypatch.delenv("BOARDPROOF_FORBIDDEN_FILE")
    f = _write(tmp_path, "f.md", "clean")
    argv = ["create", "--title", "ok", "--body-file", str(f)]
    if how == "flag":
        argv.insert(0, "--no-identity-check")
    else:
        monkeypatch.setenv("BOARDPROOF_ALLOW_UNCHECKED", "1")
    assert issues.main(argv) == 0
    out = capsys.readouterr()
    assert "WARNING" in out.err and "identity check" in out.err
    assert "WARNING" in out.out
    assert _pick(fake_gh, "POST", "issues")


def test_opt_out_still_applies_the_builtin_patterns(fake_gh, tmp_path, monkeypatch):
    monkeypatch.delenv("BOARDPROOF_FORBIDDEN_FILE")
    f = _write(tmp_path, "p.md", f"see {PLANTED_PATH}\n")
    assert issues.main(["--no-identity-check", "create", "--title", "ok", "--body-file", str(f)]) == 2
    assert _writes(fake_gh) == []


def test_batch_with_a_name_only_in_a_title_or_only_in_a_label_is_refused(fake_gh, tmp_path, monkeypatch):
    _forbidden(tmp_path, monkeypatch)
    for field, old, new in (("title", "Title: Base thing", f"Title: Base {SYNTHETIC_NAME}"),
                            ("label", "Labels: build\n\nFormerly build ticket 112",
                             f"Labels: build, {SYNTHETIC_NAME}\n\nFormerly build ticket 112")):
        d = tmp_path / ("b-" + field)
        d.mkdir()
        _write(d, "a.md", BATCH_B.replace(old, new))
        assert BATCH_B.replace(old, new) != BATCH_B, field
        assert issues.main(["create-batch", str(d)]) == 2, field
        assert _writes(fake_gh) == [], field


def test_comment_close_and_list_check_the_repository_first(fake_gh, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_GH_REPO_DOWN", "1")
    f = _write(tmp_path, "f.md", "clean")
    for argv in (["comment", "4", "--body-file", str(f)], ["close", "4"],
                 ["close", "4", "--comment-file", str(f)]):
        assert issues.main(argv) == 3, argv
        assert "repository is not reachable" in capsys.readouterr().err
    assert [c for c in fake_gh() if c["path"] != "repos/example/repo"] == []


@pytest.mark.parametrize("bad", ["abc", "3x", "#", "3 --label x", "-1", "#a"])
def test_blocked_by_must_be_a_number(fake_gh, tmp_path, bad):
    f = _write(tmp_path, "f.md", "clean")
    assert issues.main(["create", "--title", "ok", "--body-file", str(f), "--blocked-by", bad]) == 2
    assert _writes(fake_gh) == []


def test_blocked_by_accepts_digits_and_hash_digits(fake_gh, tmp_path):
    f = _write(tmp_path, "f.md", "clean")
    assert issues.main(["create", "--title", "ok", "--body-file", str(f),
                        "--blocked-by", "#4", "--blocked-by", "5"]) == 0


@pytest.mark.parametrize("argv", [["show", "1"], ["list"], ["label-sync"], ["comment", "1", "--body-file", "x"],
                                  ["close", "1"], ["create-batch", "x"]])
def test_no_repository_given_is_refused_not_guessed_from_the_directory(fake_gh, monkeypatch, capsys, argv):
    monkeypatch.delenv("BOARDPROOF_REPO")
    assert issues.main(argv) == 2
    assert "--repo" in capsys.readouterr().err
    assert fake_gh() == []


def test_create_batch_checks_the_labels_before_the_first_write(fake_gh, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_GH_LABELS", json.dumps([{"name": "build"}, {"name": "map"}]))
    d = _batch_dir(tmp_path)
    assert issues.main(["create-batch", str(d)]) == 2
    err = capsys.readouterr().err
    assert "critical" not in err or "label-sync" in err
    assert "label-sync" in err
    assert _pick(fake_gh, "POST", "issues") == []


def test_prose_after_blocked_by_is_not_a_dependency_but_an_unknown_id_is(fake_gh, tmp_path):
    d = tmp_path / "prose"
    d.mkdir()
    _write(d, "a.md", BATCH_B.replace("Formerly build ticket 112.",
                                      "Blocked by every other thing, and blocked by nothing."))
    assert issues.main(["create-batch", str(d), "--dry-run"]) == 0
    d2 = tmp_path / "unknown"
    d2.mkdir()
    _write(d2, "a.md", BATCH_B.replace("Formerly build ticket 112.", "Blocked by build-999"))
    assert issues.main(["create-batch", str(d2), "--dry-run"]) == 2
    assert _writes(fake_gh) == []


def test_create_with_an_unknown_label_is_refused_and_sends_nothing(fake_gh, tmp_path, capsys):
    f = _write(tmp_path, "f.md", "clean")
    assert issues.main(["create", "--title", "ok", "--body-file", str(f), "--label", "nosuch"]) == 2
    err = capsys.readouterr().err
    assert "nosuch" in err and "label-sync" in err
    assert _writes(fake_gh) == []


def test_show_refuses_a_pull_request_number(fake_gh, capsys):
    assert issues.main(["show", "900"]) == 1
    out = capsys.readouterr()
    assert out.out == "" and "pull request" in out.err
    assert not any("/comments" in c["path"] for c in fake_gh())


@pytest.mark.parametrize("answer", ["{}", "not json", "[]", '{"number": "7"}'])
def test_create_without_an_issue_number_in_the_answer_exits_1(fake_gh, tmp_path, monkeypatch, answer):
    monkeypatch.setenv("FAKE_GH_POST_ISSUES", answer)
    f = _write(tmp_path, "f.md", "clean")
    assert issues.main(["create", "--title", "ok", "--body-file", str(f)]) == 1


def test_create_batch_stops_at_the_first_item_without_a_number(fake_gh, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_GH_POST_ISSUES", "{}")
    d = _batch_dir(tmp_path)
    assert issues.main(["create-batch", str(d)]) == 1
    assert len(_pick(fake_gh, "POST", "issues")) == 1
    assert "None" not in capsys.readouterr().out


def test_list_with_an_object_instead_of_a_list_exits_1(fake_gh, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_GH_LIST_RAW", '{"message": "x"}')
    assert issues.main(["list"]) == 1
    assert capsys.readouterr().out == ""


def test_create_batch_refuses_when_the_label_list_is_not_a_list(fake_gh, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_GH_LABELS_RAW", '{"message": "x"}')
    d = _batch_dir(tmp_path)
    assert issues.main(["create-batch", str(d)]) == 2
    assert _writes(fake_gh) == []


def test_comment_and_close_refuse_a_pull_request_number(fake_gh, tmp_path, capsys):
    f = _write(tmp_path, "f.md", "clean")
    for argv in (["comment", "900", "--body-file", str(f)], ["close", "900"],
                 ["close", "900", "--comment-file", str(f)]):
        assert issues.main(argv) == 1, argv
        assert "pull request" in capsys.readouterr().err
    assert _writes(fake_gh) == []


def test_comment_on_a_missing_issue_exits_1_without_a_write(fake_gh, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_GH_FAIL", "GET issues/5")
    f = _write(tmp_path, "f.md", "clean")
    assert issues.main(["comment", "5", "--body-file", str(f)]) == 1
    assert _writes(fake_gh) == []


@pytest.mark.parametrize("bad", [".", "..", "./x", "x/.", "../..", "x/.."])
def test_dot_segments_in_the_repo_are_refused(fake_gh, monkeypatch, capsys, bad):
    monkeypatch.delenv("BOARDPROOF_REPO")
    assert issues.main(["--repo", bad, "show", "2"]) == 2
    assert fake_gh() == []


def test_label_sync_creates_only_on_gh_404_not_on_any_text_with_404(fake_gh, monkeypatch):
    monkeypatch.setenv("FAKE_GH_FAIL", "PATCH labels/map")
    monkeypatch.setenv("FAKE_GH_FAIL_TEXT", "HTTP 500: upstream said 404 somewhere")
    assert issues.main(["label-sync"]) == 1
    assert [c for c in fake_gh() if c["method"] == "POST"] == []
