"""Guards for the Claude Code plugin and marketplace manifests (issue 746).

Verifies without requiring the `claude` CLI:
- valid JSON and required keys in `.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json`;
- no pinned `version` in either manifest (so users are not stranded on an old cached copy);
- single-source-of-truth skills pointing at `./.claude/skills` (no duplicate root `skills/` copy);
- inline `mcpServers.boardproof` using `uvx` and GitHub's zip URL (matching README.md, never `git+https`);
- root `.mcp.json` remains untouched (still the checkout's local server);
- no submodule path (`docs/playbook`, `third_party/JLCPCB-Kicad-Library`) in manifests or skills;
- no bare checkout-only path reference (`docs/...`, `CLAUDE.md`, `scripts/...`, etc.) in any skill.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_JSON = ROOT / ".claude-plugin" / "plugin.json"
MARKETPLACE_JSON = ROOT / ".claude-plugin" / "marketplace.json"
ROOT_MCP_JSON = ROOT / ".mcp.json"
SKILLS_DIR = ROOT / ".claude" / "skills"
ZIP_URL = "https://github.com/TotallyNotAHackerTrustMeIAmADolphin/boardproof/archive/refs/heads/main.zip"
EXPECTED_FROM = f"boardproof[krt,copilot] @ {ZIP_URL}"

_URL = re.compile(r"https?://[^\s)>\"']+")
_CHECKOUT_PATH = re.compile(
    r"(?<![\w/.-])(?:\.\.?/)*(?:docs/|CLAUDE\.md\b|scripts/|src/|tests/|evals/|\.claude/)"
)
_SUBMODULE_PATH = re.compile(r"docs/playbook|third_party/JLCPCB-Kicad-Library")


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_plugin_and_marketplace_manifests_are_valid():
    plugin = _load_json(PLUGIN_JSON)
    marketplace = _load_json(MARKETPLACE_JSON)

    assert plugin["name"] == "boardproof"
    assert plugin.get("description")
    assert plugin["author"]["name"]
    assert "version" not in plugin, "omit version so users track commits instead of staying pinned"

    assert marketplace["name"] == "boardproof"
    assert marketplace["owner"]["name"]
    assert len(marketplace["plugins"]) == 1
    entry = marketplace["plugins"][0]
    assert entry["name"] == plugin["name"]
    assert entry["source"] == "./"
    assert "version" not in entry, "omit version so users track commits instead of staying pinned"


def test_plugin_uses_single_source_skills_without_duplicate_copy():
    plugin = _load_json(PLUGIN_JSON)
    skills_ref = plugin["skills"]
    assert skills_ref == "./.claude/skills"
    assert (ROOT / skills_ref.removeprefix("./")).is_dir()
    root_skills = ROOT / "skills"
    assert not root_skills.exists() and not root_skills.is_symlink(), (
        "do not keep a duplicate or symlinked root skills/ directory"
    )


def test_plugin_mcp_server_uses_uvx_zip_url_and_matches_readme():
    plugin = _load_json(PLUGIN_JSON)
    assert list(plugin["mcpServers"]) == ["boardproof"]
    server = plugin["mcpServers"]["boardproof"]
    assert server["command"] == "uvx"
    assert server["args"] == ["--from", EXPECTED_FROM, "boardproof"]
    assert "git+https" not in json.dumps(plugin)

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert EXPECTED_FROM in readme
    assert "claude plugin install boardproof --marketplace TotallyNotAHackerTrustMeIAmADolphin/boardproof" in readme
    assert "/plugin install boardproof --marketplace TotallyNotAHackerTrustMeIAmADolphin/boardproof" in readme


def test_root_mcp_json_stays_local_checkout_config():
    root_mcp = _load_json(ROOT_MCP_JSON)
    server = root_mcp["mcpServers"]["boardproof"]
    assert server["command"] == "python"
    assert server["args"] == ["${CLAUDE_PROJECT_DIR:-.}/scripts/mcp_server.py"]


_REPO_BLOB_PREFIX = "https://github.com/TotallyNotAHackerTrustMeIAmADolphin/boardproof/blob/main/"
_MD_REPO_LINK = re.compile(
    r"\[[^\]]*\]\(" + re.escape(_REPO_BLOB_PREFIX) + r"([^)#\s]+)(?:#[^)\s]*)?\)"
)


def _checkout_path_hits(text: str) -> list[str]:
    without_urls = _URL.sub("", _MD_REPO_LINK.sub("", text))
    return [m.group(0) for m in _CHECKOUT_PATH.finditer(without_urls)]


def _broken_repo_links(text: str, root: Path) -> list[str]:
    broken: list[str] = []
    for rel in _MD_REPO_LINK.findall(text):
        target = root / rel
        if not target.exists():
            broken.append(rel)
    return broken


def test_the_plugin_overrides_every_server_of_the_root_mcp_json():
    # "source": "./" makes the repository root the plugin root, so Claude Code reads the root .mcp.json as part of the
    # plugin too (seen in `claude plugin validate`). Its servers run a script under the user's project folder; only an
    # inline server of the same name replaces one.
    assert set(_load_json(ROOT_MCP_JSON)["mcpServers"]) <= set(_load_json(PLUGIN_JSON)["mcpServers"])


def test_skills_and_manifests_have_no_submodule_or_checkout_only_paths():
    for manifest in (PLUGIN_JSON, MARKETPLACE_JSON):
        text = manifest.read_text(encoding="utf-8")
        assert not _SUBMODULE_PATH.search(text), f"submodule path in {manifest.name}"

    assert len(sorted(SKILLS_DIR.glob("*/SKILL.md"))) >= 6
    skill_files = sorted(SKILLS_DIR.glob("*/*.md"))
    problems: list[str] = []
    for path in skill_files:
        text = path.read_text(encoding="utf-8")
        if _SUBMODULE_PATH.search(text):
            problems.append(f"{path.relative_to(ROOT)}: submodule path")
        for hit in _checkout_path_hits(text):
            problems.append(f"{path.relative_to(ROOT)}: bare checkout path {hit!r}")
        for rel in _broken_repo_links(text, ROOT):
            problems.append(f"{path.relative_to(ROOT)}: broken repo link {rel!r}")
    assert not problems, "\n".join(problems)


def test_checkout_path_scanner_catches_bare_and_relative_paths_and_checks_links():
    assert _checkout_path_hits("See docs/TESTING.md and CLAUDE.md and scripts/foo.py.") == [
        "docs/",
        "CLAUDE.md",
        "scripts/",
    ]
    assert _checkout_path_hits(
        "See ./docs/TESTING.md, ./scripts/mcp_server.py, ./CLAUDE.md, and ../docs/ARCHITECTURE.md."
    ) == [
        "./docs/",
        "./scripts/",
        "./CLAUDE.md",
        "../docs/",
    ]
    assert (
        _checkout_path_hits(
            f"See [docs/TESTING.md]({_REPO_BLOB_PREFIX}docs/TESTING.md)."
        )
        == []
    )
    assert _checkout_path_hits("Check [docs/MISSING.md](https://example.com/nope).") == [
        "docs/"
    ]
    assert _broken_repo_links(
        f"See [docs/MISSING.md]({_REPO_BLOB_PREFIX}docs/MISSING.md).", ROOT
    ) == ["docs/MISSING.md"]
