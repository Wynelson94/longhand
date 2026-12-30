"""Recall when two projects fixed the same file (issues #150 and #151).

"Continue yesterday's fix" has to find the fixes, and has to say which project
each one came from.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from longhand.parser import JSONLParser
from longhand.recall.narrative import build_narrative
from longhand.recall.project_match import ProjectMatch
from longhand.recall.recall_pipeline import recall
from longhand.storage.store import LonghandStore

MST = timezone(timedelta(hours=-7))
NOW = datetime(2026, 7, 11, 13, 0, tzinfo=MST)


def _ingest_fix(
    store: LonghandStore, tmp_path: Path, project: str, sid: str, start: datetime, error: str
) -> None:
    """One session in `project`: auth.ts fails a test, gets edited, passes."""
    root = tmp_path / "Projects" / project
    (root / ".git").mkdir(parents=True)
    (root / "package.json").write_text(json.dumps({"name": project}))

    def use(tool_id: str, name: str, args: dict) -> tuple[str, list]:
        return "assistant", [{"type": "tool_use", "id": sid + tool_id, "name": name, "input": args}]

    def result(tool_id: str, text: str, is_error: bool = False) -> tuple[str, list]:
        block = {"type": "tool_result", "tool_use_id": sid + tool_id, "content": text}
        return "user", [{**block, "is_error": is_error}]

    edit = {"file_path": str(root / "src/auth.ts"), "old_string": "a", "new_string": "b"}
    turns = [
        ("user", "The login in auth.ts is broken, please fix it"),
        use("t1", "Bash", {"command": "npm test"}),
        result("t1", error, is_error=True),
        ("assistant", [{"type": "text", "text": f"The cause is in auth.ts. {error}. Fixing it."}]),
        use("t2", "Edit", edit),
        result("t2", "ok"),
        use("t3", "Bash", {"command": "npm test"}),
        result("t3", "Tests: 12 passed, 12 total"),
    ]
    entries = [
        {
            "type": role,
            "uuid": f"{sid}-{i}",
            "parentUuid": None,
            "sessionId": sid,
            "timestamp": (start + timedelta(seconds=20 * i))
            .astimezone(timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "cwd": str(root),
            "isSidechain": False,
            "message": {"role": role, "model": "test", "content": content},
        }
        for i, (role, content) in enumerate(turns)
    ]
    path = tmp_path / f"{sid}.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))
    parser = JSONLParser(path)
    events = list(parser.parse_events())
    store.ingest_session(parser.build_session(events), events)


@pytest.fixture
def two_projects(temp_store, tmp_path):
    morning = datetime(2026, 7, 10, 8, 0, tzinfo=MST)
    evening = datetime(2026, 7, 10, 21, 0, tzinfo=MST)  # less than 24 h before NOW
    long_ago = datetime(2026, 5, 1, 8, 0, tzinfo=MST)
    expiry = "TypeError: token expiry undefined in auth.ts"
    cookie = "TypeError: cookie parser undefined in auth.ts"
    _ingest_fix(temp_store, tmp_path, "storefront", "aaaaaaaa-1", morning, expiry)
    _ingest_fix(temp_store, tmp_path, "warehouse", "bbbbbbbb-2", evening, cookie)
    _ingest_fix(temp_store, tmp_path, "oldthing", "cccccccc-3", long_ago, expiry)
    return temp_store


def _sessions(items: list[dict]) -> set[str]:
    return {item["session_id"] for item in items}


def test_yesterdays_fix_finds_both_projects_and_names_them(two_projects):
    result = recall(two_projects, "continue yesterday's fix", now=NOW)

    # So short a query may be answered by segments instead of episodes; either
    # way both projects are shown, and older work is not.
    assert _sessions(result.episodes + result.segments) == {"aaaaaaaa-1", "bbbbbbbb-2"}
    assert "storefront" in result.narrative
    assert "warehouse" in result.narrative
    assert "oldthing" not in result.narrative


def test_naming_the_project_scopes_the_answer(two_projects):
    result = recall(two_projects, "continue yesterday's warehouse fix", now=NOW)

    assert _sessions(result.episodes + result.segments) == {"bbbbbbbb-2"}
    assert "**Found it:** warehouse" in result.narrative


def test_header_names_the_project_the_fix_came_from(two_projects):
    result = recall(two_projects, "storefront or warehouse: token expiry in auth.ts", now=NOW)

    # The query's best project match is not where the best fix came from.
    assert result.project_matches[0].display_name == "warehouse"
    assert result.episodes[0]["session_id"] == "aaaaaaaa-1"
    assert "**Found it:** storefront" in result.narrative


def test_every_vector_search_honors_the_window(two_projects):
    window = {"since": "2026-07-10T00:00:00Z", "until": "2026-07-11T07:00:00+00:00"}
    vectors = two_projects.vectors
    for search in (vectors.search_sessions, vectors.search_segments, vectors.search_episodes):
        hits = search(query="auth.ts login", n_results=10, **window)
        assert {h["metadata"]["session_id"] for h in hits} == {"aaaaaaaa-1", "bbbbbbbb-2"}


def test_window_search_widens_past_closer_matches_outside_it(temp_store):
    vectors = temp_store.vectors
    items = [
        {
            "episode_id": f"old{i}",
            "text": "login token bug",
            "metadata": {"ended_at": "2025-01-01T00:00:00+00:00"},
        }
        for i in range(30)
    ]
    items.append(
        {
            "episode_id": "wanted",
            "text": "gardening notes about tomatoes",
            "metadata": {"ended_at": "2026-07-10T12:00:00+00:00"},
        }
    )
    vectors.add_episode_embeddings_batch(items)

    hits = vectors.search_episodes("login token bug", n_results=1, since="2026-07-01")
    assert [h["episode_id"] for h in hits] == ["wanted"]


def test_segment_header_uses_the_segments_own_project():
    match = ProjectMatch("p1", "storefront", None, "/x", 2.0, [])
    segment = {"session_id": "bbbbbbbb-2", "project_id": "p2", "topic": "cookies"}
    narrative = build_narrative(
        "auth", [match], [], {}, segments=[segment], project_names={"p2": "warehouse"}
    )
    assert "**Found it:** warehouse" in narrative
