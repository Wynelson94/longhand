"""What comes back to Claude: bounded output, a working scope opt-out, honest filters."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from longhand import mcp_server
from longhand.parser import JSONLParser
from longhand.storage import LonghandStore

SESSION = "test-session-1"
FILE = "/tmp/test/sample.py"


def _text(store: LonghandStore, tool: str, **arguments: Any) -> str:
    return asyncio.run(mcp_server._DISPATCH[tool](store, arguments))[0].text


@pytest.fixture
def store(temp_store: LonghandStore, sample_session_file: Path) -> LonghandStore:
    parser = JSONLParser(sample_session_file)
    events = list(parser.parse_events())
    temp_store.ingest_session(parser.build_session(events), events)
    return temp_store


def _add_edits(store: LonghandStore, count: int, content: str = "x") -> None:
    """`count` more writes of FILE, dated after everything the fixture did."""
    with store.sqlite.connect() as conn:
        row = dict(
            conn.execute("SELECT * FROM events WHERE event_type = 'tool_call' LIMIT 1").fetchone()
        )
        for n in range(count):
            row.update(
                event_id=f"added-{n:04}",
                sequence=10_000 + n,
                timestamp=f"2099-01-01T00:{n // 60:02}:{n % 60:02}+00:00",
                tool_name="Write",
                file_path=FILE,
                file_operation="write",
                old_content=None,
                new_content=f"{n}:{content}",
            )
            columns = ", ".join(row)
            marks = ", ".join("?" for _ in row)
            conn.execute(f"INSERT INTO events ({columns}) VALUES ({marks})", list(row.values()))


# ─── Caps (#103) ──────────────────────────────────────────────────────────────


def test_every_listed_tool_accepts_max_chars() -> None:
    for tool in asyncio.run(mcp_server.list_tools()):
        prop = tool.inputSchema["properties"].get("max_chars")
        assert prop, f"{tool.name} has no max_chars"
        assert 0 < prop["default"] <= mcp_server.MAX_OUTPUT_CHARS


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("list_sessions", {}),
        ("list_projects", {}),
        ("get_file_history", {"file_path": FILE}),
        ("get_stats", {}),
        ("reconcile", {}),
    ],
)
def test_newly_capped_tools_obey_max_chars(
    store: LonghandStore, monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any]
) -> None:
    report = SimpleNamespace(to_dict=lambda: {"missing": ["m" * 500]})
    monkeypatch.setattr(mcp_server, "run_reconcile", lambda store, fix: report)
    _add_edits(store, 1)
    whole = _text(store, tool, **arguments)
    cut = _text(store, tool, max_chars=60, **arguments)
    assert cut.startswith(whole[:60])
    assert "truncated at 60 chars" in cut
    assert len(cut) < 250


def test_the_modes_that_skipped_the_cap_are_capped(
    store: LonghandStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    big = "y" * 300_000
    session = {"session_id": SESSION, "note": big}
    monkeypatch.setattr(store.sqlite, "list_sessions", lambda **kwargs: [session])
    monkeypatch.setattr(store.sqlite, "query_episodes", lambda **kwargs: [{"note": big}])
    monkeypatch.setattr(store.sqlite, "get_episode", lambda episode_id: {"note": big})
    monkeypatch.setattr(store.sqlite, "list_plans", lambda limit: [{"note": big}])
    match = SimpleNamespace(
        project_id="p", display_name=big, category="", canonical_path="", score=1, reasons=[]
    )
    monkeypatch.setattr(mcp_server, "match_projects", lambda **kwargs: [match])
    for tool, arguments, cap in [
        ("list_sessions", {"project_id": "p"}, 16_000),
        ("list_projects", {"match": "p"}, 16_000),
        ("find_episodes", {}, 50_000),
        ("find_episodes", {"episode_id": "e"}, 50_000),
        ("list_plans", {}, 50_000),
    ]:
        assert f"truncated at {cap} chars" in _text(store, tool, **arguments), tool
        assert "truncated at 90 chars" in _text(store, tool, max_chars=90, **arguments), tool


@pytest.mark.parametrize("value", [0, -1, "0"])
def test_zero_or_less_means_the_default_cap(value: Any) -> None:
    assert mcp_server._max_chars(value, 12_000) == 12_000


def test_a_long_file_is_replayed_in_parts_that_add_up(store: LonghandStore) -> None:
    _add_edits(store, 1, content="é\n" * 125_000)
    parts, offset = [], 0
    while offset is not None:
        page = json.loads(
            _text(store, "replay_file", session_id=SESSION, file_path=FILE, offset=offset)
        )
        parts.append(page["content"])
        offset = page["next_offset"]
    assert [len(p) for p in parts] == [100_000, 100_000, 50_002]
    assert "".join(parts) == "0:" + "é\n" * 125_000
    assert page["content_chars"] == 250_002


def test_a_file_that_fits_has_no_paging_fields(store: LonghandStore) -> None:
    _add_edits(store, 1)
    page = json.loads(_text(store, "replay_file", session_id=SESSION, file_path=FILE))
    assert "next_offset" not in page
    assert len(page["content"]) == page["content_chars"]


def test_file_history_limit_keeps_the_newest_edits(store: LonghandStore) -> None:
    _add_edits(store, 5)
    rows = json.loads(_text(store, "get_file_history", file_path=FILE, limit=2))
    assert [r["event_id"] for r in rows] == ["added-0003", "added-0004"]


# ─── Scope (#102) ─────────────────────────────────────────────────────────────


def test_auto_scope_can_be_turned_off_as_the_hint_says(
    store: LonghandStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    match = SimpleNamespace(project_id="p", display_name="elsewhere", score=1.0)
    monkeypatch.setattr(mcp_server, "match_projects", lambda *args, **kwargs: [match])
    monkeypatch.setattr(store.sqlite, "list_projects", lambda **kwargs: [{"project_id": "p"}])

    scoped = json.loads(_text(store, "search", query="fix the bug"))
    assert (scoped["auto_scoped_to"], scoped["hits"]) == ("elsewhere", [])
    assert "auto_scope=false" in scoped["auto_scope_hint"]

    for off in (False, "false"):
        hits = json.loads(_text(store, "search", query="fix the bug", auto_scope=off))
        assert isinstance(hits, list) and hits


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("search", {"query": "bug"}),
        ("find_commits", {"query": "fix"}),
        ("get_file_history", {"file_path": FILE}),
    ],
)
def test_an_unknown_session_is_reported_not_ignored(
    store: LonghandStore, tool: str, arguments: dict[str, Any]
) -> None:
    text = _text(store, tool, session_id="no-such-session", **arguments)
    assert text == "No session matching: no-such-session"


# ─── Stats (#106) ─────────────────────────────────────────────────────────────


def test_stats_names_the_store_it_read(store: LonghandStore) -> None:
    assert json.loads(_text(store, "get_stats"))["data_dir"] == str(store.data_dir)
