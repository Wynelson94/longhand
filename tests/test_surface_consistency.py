"""Docs must not out-live the surface they describe.

This exists because of a real, shipped regression. PR #69 fixed the README's
Tests badge but missed the closing line of the same file, which still claimed
"316 unit tests passing. All 19 MCP tools stress-tested." — wrong on both
counts, contradicting its own badge two screens above, for two weeks. PR #72
fixed it by hand, along with an undated corpus block and a distribution blurb
claiming 17 MCP tools.

Hand-fixing a count is not a fix; it is the same bug waiting to recur. These
tests assert the docs against the code, so the next drift fails CI instead of
shipping.

Counts are derived, never hardcoded — a test that hardcodes 13 has to be
hand-edited too, which is the very failure mode it is meant to prevent.
"""

from __future__ import annotations

import asyncio
import importlib.util
import re
from pathlib import Path
from typing import Any

import pytest

from longhand import mcp_server
from longhand.cli import app

REPO = Path(__file__).parent.parent
README = REPO / "README.md"
CLAUDE_MD = REPO / "CLAUDE.md"


def _listed_tools() -> set[str]:
    return {t.name for t in asyncio.run(mcp_server.list_tools())}


def _doc_checker() -> Any:
    spec = importlib.util.spec_from_file_location(
        "check_docs_surface", REPO / "scripts" / "check_docs_surface.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ─── MCP surface ─────────────────────────────────────────────────────────────


def test_readme_mcp_tool_count_matches_the_listing():
    """The count in the docs is the number of tools a user actually sees."""
    listed = len(_listed_tools())
    claims = [int(n) for n in re.findall(r"(\d+)\s+MCP tools", README.read_text())]
    assert claims, "README no longer states an MCP tool count — update this test or the README"
    for claimed in claims:
        assert claimed == listed, (
            f"README claims {claimed} MCP tools; list_tools() returns {listed}"
        )


def test_retired_tools_are_absent_from_the_listing_but_still_dispatch():
    """The two halves of Promise 1 that are easy to break independently."""
    listed = _listed_tools()
    retired = set(mcp_server._RETIRED_TOOLS)
    assert not (listed & retired), f"retired tools leaked back into the listing: {listed & retired}"
    for name in retired:
        assert name in mcp_server._DISPATCH, f"retired tool {name} stopped answering"


def test_claude_md_names_only_real_tools():
    """Backticked tool names in CLAUDE.md must resolve to something callable.

    CLAUDE.md is instructions to an agent — a name that no longer exists sends
    it down a dead path.
    """
    text = CLAUDE_MD.read_text()
    known = _listed_tools() | set(mcp_server._DISPATCH)
    # Only check names we already know are tool-shaped; prose words in
    # backticks are not our business.
    mentioned = {m for m in re.findall(r"`([a-z_]+)`", text) if m in known or m.endswith("_tool")}
    unknown = {m for m in mentioned if m not in known}
    assert not unknown, f"CLAUDE.md names tools that do not exist: {sorted(unknown)}"


# ─── CLI surface ─────────────────────────────────────────────────────────────


def test_docs_do_not_advertise_removed_commands():
    """The 1.0 removals must not survive anywhere in user-facing docs.

    Substring matching would be useless here (`status` contains no removal,
    but `continue` appears inside ordinary prose), so match a command
    invocation shape: `longhand <name>`.
    """
    removed = ["recap", "continue", "patterns", "reanalyze"]
    registered = {
        (info.name or info.callback.__name__.replace("_", "-")) for info in app.registered_commands
    }
    for name in removed:
        assert name not in registered, f"{name} was supposed to be removed at 1.0"

    for doc in (README, CLAUDE_MD):
        text = doc.read_text()
        for name in removed:
            # Allow prose that explains the removal; forbid anything that
            # reads as a live invocation the user could copy.
            for line in text.splitlines():
                if re.search(rf"^\s*longhand {name}\b", line):
                    raise AssertionError(f"{doc.name} still shows `longhand {name}` as usable")


# ─── Runtime text ────────────────────────────────────────────────────────────
#
# The docs tests above guard README and CLAUDE.md. The program also tells users
# and agents what to run next — setup's closing hints, recall's footers, tool
# descriptions — and at 1.2.2 all three still pointed at things 1.0 removed.


def test_runtime_command_suggestions_name_real_commands():
    """`setup` ended by suggesting `longhand recap`, removed at 1.0.

    Suggestions are written as `longhand X` in backticks or [cyan]longhand X
    in Rich markup; each X must be a registered command (hidden ones count —
    they are real entry points).
    """
    import typer.main

    registered = set(typer.main.get_command(app).commands)
    package = Path(mcp_server.__file__).parent
    unknown = []
    for path in sorted(package.rglob("*.py")):
        for match in re.finditer(
            r"(?:\[cyan\]|`)longhand ([a-z][a-z0-9-]*)", path.read_text(encoding="utf-8")
        ):
            if match.group(1) not in registered:
                unknown.append(f"{path.relative_to(package)}: longhand {match.group(1)}")
    assert not unknown, f"runtime text suggests commands that do not exist: {unknown}"


def test_tool_descriptions_never_send_claude_to_a_retired_tool():
    """get_session_timeline told Claude to "use search_in_context instead"."""
    retired = set(mcp_server._RETIRED_TOOLS)
    offenders = []
    for tool in asyncio.run(mcp_server.list_tools()):
        properties = tool.inputSchema.get("properties") or {}
        texts = [tool.description or ""] + [p.get("description") or "" for p in properties.values()]
        for text in texts:
            for name in retired:
                if re.search(rf"\buse\s+`?{name}\b", text):
                    offenders.append(f"{tool.name} -> {name}")
    assert not offenders, f"tool descriptions point at retired tools: {offenders}"


def test_recall_narratives_never_send_claude_to_a_retired_tool():
    """All three recall footers told Claude to call `search_in_context(...)`."""
    from longhand.recall.narrative import build_narrative

    segment = {
        "session_id": "abcdef1234567890",
        "topic": "the login bug",
        "summary": "we fixed the login bug",
        "started_at": "2026-09-01T10:00:00+00:00",
        "ended_at": "2026-09-01T11:00:00+00:00",
    }
    episode = {"session_id": "0123456789abcdef", "problem_description": "login fails"}
    snippet = {"session_id": "fedcba9876543210", "content": "login", "timestamp": None}
    narratives = {
        "segments": build_narrative("login bug", [], [], {}, segments=[segment]),
        "fallback": build_narrative("login bug", [], [], {}, fallback_snippets=[snippet]),
        "secondary": build_narrative("login bug", [], [episode], {}, secondary_segments=[segment]),
    }
    for mode, text in narratives.items():
        for name in mcp_server._RETIRED_TOOLS:
            assert name not in text, f"{mode} narrative tells Claude to call retired {name}"


# ─── Measured figures ────────────────────────────────────────────────────────


def test_docs_agree_with_the_code():
    """Every doc, every count, every occurrence.

    #69 fixed the README badge and missed the prose; the plugin README went
    months claiming 17 tools and 103 tests because nothing read it (#107).
    """
    checker = _doc_checker()
    tests = checker.collected_test_count()
    if tests is None:
        pytest.skip("could not parse pytest's collection output")
    facts = {
        "tools": len(_listed_tools()),
        "tests": tests,
        "retired": set(mcp_server._RETIRED_TOOLS),
    }
    found = {
        str(doc.relative_to(REPO)): checker.problems(doc.read_text(encoding="utf-8"), **facts)
        for doc in checker.DOCS
    }
    assert not {doc: p for doc, p in found.items() if p}

    # The check is only worth something while the docs still state the counts.
    assert f"tests-{tests}%20passing" in README.read_text(encoding="utf-8")
    plugin_readme = (REPO / ".claude-plugin" / "README.md").read_text(encoding="utf-8")
    assert f"{tests} unit tests passing" in plugin_readme
    assert f"{facts['tools']} MCP tools" in plugin_readme


@pytest.mark.parametrize(
    "claim",
    [
        "gives Claude Code 17 MCP tools",
        "exposes **16 active tools**",
        "5 of the 16 tools",
        "tests-7%20passing",
        "7 unit tests passing",
        "7 tests in the suite",
        "- **`get_episode`** — full detail",
        "Use `search_in_context` for that",
        "longhand recap",
    ],
)
def test_doc_checker_catches(claim: str):
    retired = set(mcp_server._RETIRED_TOOLS)
    assert _doc_checker().problems(claim, tools=13, tests=900, retired=retired)


def test_doc_checker_allows_explaining_a_retired_name():
    text = "`get_episode` → `find_episodes`. Don't call `get_episode`. All 13 MCP tools."
    retired = set(mcp_server._RETIRED_TOOLS)
    assert _doc_checker().problems(text, tools=13, tests=900, retired=retired) == []


def test_corpus_figures_carry_a_measurement_date():
    """A session/event count with no date is a claim that silently rots.

    The Stats section is the one place figures are quoted at scale, so it must
    say when it was measured.
    """
    text = README.read_text()
    stats = text.split("## Stats", 1)
    assert len(stats) == 2, "README lost its Stats section"
    body = stats[1].split("\n## ", 1)[0]

    assert re.search(r"measured \d{4}-\d{2}-\d{2}", body), (
        "Stats block must state the date it was measured"
    )
    # The latency figures come from an older benchmark; they must say so
    # rather than reading as part of the same measurement.
    if "ms median" in body:
        assert "not re-measured" in body or re.search(r"benchmarked on[^\n]*corpus", body), (
            "latency numbers must be attributed to the benchmark that produced them"
        )
