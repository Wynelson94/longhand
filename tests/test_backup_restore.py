"""Tests for ``longhand restore``: the backup repository back into a fresh store.

The contract is the lines, not the rows: restore re-parses the exported
transcripts with the current parser. For the fixture sessions (every line
type is one the parser keeps) a re-export of the restored store reproduces
the backup's sha256 exactly, and a backup run from the restored store has
nothing to add.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from longhand.backup.export import (
    export_session,
    read_session_json,
    session_rel_dir,
    write_manifest,
)
from longhand.backup.gitrepo import GitRepo, git_executable
from longhand.backup.restore import (
    RestoreReport,
    copy_config_if_absent,
    iter_backup_sessions,
    materialize_transcript,
    restore_backup,
)
from longhand.backup.service import BackupConfig, run_backup
from longhand.backup.state import BackupState
from longhand.cli import app
from longhand.parser import JSONLParser

CODEX_FIXTURE = Path(__file__).parent / "fixtures" / "codex_shapes" / "entries.jsonl"

pytestmark = [
    pytest.mark.skipif(git_executable() is None, reason="git is not installed"),
    pytest.mark.usefixtures("isolated_git_config"),
]


def _session_file_for(tmp_path: Path, session_id: str, text: str) -> Path:
    path = tmp_path / f"{session_id}.jsonl"
    entries = [
        {
            "type": "user",
            "uuid": f"{session_id}-user-1",
            "parentUuid": None,
            "sessionId": session_id,
            "timestamp": "2026-06-01T09:00:00.000Z",
            "cwd": "/Users/tester/test-project",
            "gitBranch": "main",
            "isSidechain": False,
            "message": {"role": "user", "content": text},
        }
    ]
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    return path


def _ingest(store: Any, path: Path) -> None:
    parser = JSONLParser(path)
    events = list(parser.parse_events())
    session = parser.build_session(events)
    store.ingest_session(session, events, run_analysis=False)


def _fresh_store(tmp_path: Path, name: str) -> Any:
    from longhand.storage import LonghandStore

    return LonghandStore(data_dir=tmp_path / name)


def _event_count(sqlite: Any, session_id: str) -> int:
    with sqlite.connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM events WHERE session_id = ?", (session_id,)
        ).fetchone()
    return int(row[0])


def _bare_head(bare: Path) -> str:
    git = git_executable()
    assert git is not None
    proc = subprocess.run(
        [git, "--git-dir", str(bare), "rev-parse", "main"], capture_output=True, text=True
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _backup_sha(repo_root: Path, sqlite: Any, session_id: str) -> str:
    row = sqlite.get_session(session_id)
    assert row is not None
    return str(read_session_json(repo_root / Path(session_rel_dir(row)))["sha256"])


@pytest.fixture
def backed_up(
    temp_store: Any,
    tmp_path: Path,
    bare_remote: Path,
    sample_session_file: Path,
    multi_edit_session_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> SimpleNamespace:
    """Two Claude sessions backed up to the bare remote; the clone at tmp/backup."""
    monkeypatch.setattr("longhand.parser.redaction_enabled", lambda: False)
    _ingest(temp_store, sample_session_file)
    _ingest(temp_store, multi_edit_session_file)
    (temp_store.data_dir / "config.json").write_text(json.dumps({"hook": {"enabled": True}}))
    repo = GitRepo.init(tmp_path / "backup", str(bare_remote))
    BackupConfig(enabled=True, remote=str(bare_remote), path=str(repo.path)).save(
        temp_store.data_dir
    )
    report = run_backup(temp_store.sqlite, temp_store.data_dir)
    assert report.added == 2 and report.pushed is True
    return SimpleNamespace(
        store=temp_store,
        repo=repo,
        bare=bare_remote,
        tmp=tmp_path,
        ids=["test-session-1", "edit-session"],
    )


# ─── Round trip ───────────────────────────────────────────────────────────────


def test_restore_round_trip_matches_export(backed_up: SimpleNamespace) -> None:
    fresh = _fresh_store(backed_up.tmp, "restored")

    report = restore_backup(fresh, backed_up.repo.path)

    assert isinstance(report, RestoreReport)
    assert (report.imported, report.skipped, report.errors) == (2, 0, [])
    assert report.events > 0
    for sid in backed_up.ids:
        row = fresh.sqlite.get_session(sid)
        assert row is not None, sid
        assert _event_count(fresh.sqlite, sid) == _event_count(backed_up.store.sqlite, sid)
        assert row["transcript_path"].startswith(str(backed_up.repo.path))
        expected = _backup_sha(backed_up.repo.path, backed_up.store.sqlite, sid)
        again = export_session(fresh.sqlite, row, backed_up.tmp / "re-export")
        assert again.files.sha256 == expected
        assert BackupState.load(fresh.data_dir).sessions[sid].sha256 == expected
    assert not (fresh.data_dir / "backup-restore").exists()


def test_restore_second_run_skips_everything(backed_up: SimpleNamespace) -> None:
    fresh = _fresh_store(backed_up.tmp, "restored")
    restore_backup(fresh, backed_up.repo.path)

    report = restore_backup(fresh, backed_up.repo.path)

    assert (report.imported, report.skipped, report.errors) == (0, 2, [])


def test_restore_then_backup_from_restored_store_changes_nothing(
    backed_up: SimpleNamespace,
) -> None:
    fresh = _fresh_store(backed_up.tmp, "restored")
    restore_backup(fresh, backed_up.repo.path)
    clone_b = GitRepo.clone(str(backed_up.bare), backed_up.tmp / "clone-b")
    BackupConfig(enabled=True, remote=str(backed_up.bare), path=str(clone_b.path)).save(
        fresh.data_dir
    )
    head_before = _bare_head(backed_up.bare)

    report = run_backup(fresh.sqlite, fresh.data_dir)

    assert (report.planned, report.commits) == (0, 0)
    assert _bare_head(backed_up.bare) == head_before


def test_restore_handles_split_parts(
    temp_store: Any,
    tmp_path: Path,
    bare_remote: Path,
    sample_session_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("longhand.parser.redaction_enabled", lambda: False)
    _ingest(temp_store, sample_session_file)
    repo = GitRepo.init(tmp_path / "backup", str(bare_remote))
    BackupConfig(enabled=True, remote=str(bare_remote), path=str(repo.path)).save(
        temp_store.data_dir
    )
    run_backup(temp_store.sqlite, temp_store.data_dir, part_bytes=200)
    meta = read_session_json(
        repo.path / Path(session_rel_dir(temp_store.sqlite.get_session("test-session-1")))
    )
    assert len(meta["parts"]) > 1

    fresh = _fresh_store(tmp_path, "restored")
    report = restore_backup(fresh, repo.path)

    assert (report.imported, report.errors) == (1, [])
    assert _event_count(fresh.sqlite, "test-session-1") == _event_count(
        temp_store.sqlite, "test-session-1"
    )
    assert fresh.sqlite.get_session("test-session-1")["transcript_path"].endswith(meta["parts"][0])


def test_restore_codex_session(
    temp_store: Any, tmp_path: Path, bare_remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("longhand.parser.redaction_enabled", lambda: False)
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text(CODEX_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    _ingest(temp_store, rollout)
    with temp_store.sqlite.connect() as conn:
        codex_ids = [
            r[0]
            for r in conn.execute("SELECT session_id FROM sessions WHERE session_id LIKE 'codex:%'")
        ]
    assert codex_ids == ["codex:shape-codex-1"]
    repo = GitRepo.init(tmp_path / "backup", str(bare_remote))
    BackupConfig(enabled=True, remote=str(bare_remote), path=str(repo.path)).save(
        temp_store.data_dir
    )
    run_backup(temp_store.sqlite, temp_store.data_dir)

    fresh = _fresh_store(tmp_path, "restored")
    report = restore_backup(fresh, repo.path)

    assert (report.imported, report.errors) == (1, [])
    assert fresh.sqlite.get_session("codex:shape-codex-1") is not None
    assert _event_count(fresh.sqlite, "codex:shape-codex-1") == _event_count(
        temp_store.sqlite, "codex:shape-codex-1"
    )


# ─── Config, errors, format ───────────────────────────────────────────────────


def test_restore_copies_config_only_when_absent(backed_up: SimpleNamespace) -> None:
    fresh = _fresh_store(backed_up.tmp, "restored")
    report = restore_backup(fresh, backed_up.repo.path)
    assert report.config_copied is True
    copied = json.loads((fresh.data_dir / "config.json").read_text())
    assert copied["hook"] == {"enabled": True}
    assert "backup" not in copied  # the old machine's clone path and switch do not carry over

    other = _fresh_store(backed_up.tmp, "other")
    (other.data_dir / "config.json").write_text(json.dumps({"hook": {"max_episodes": 9}}))
    report = restore_backup(other, backed_up.repo.path)
    assert report.config_copied is False
    assert json.loads((other.data_dir / "config.json").read_text()) == {"hook": {"max_episodes": 9}}


def test_copy_config_if_absent_without_a_repo_config(tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir()
    (tmp_path / "data").mkdir()
    assert copy_config_if_absent(tmp_path / "repo", tmp_path / "data") is False
    assert not (tmp_path / "data" / "config.json").exists()


def test_restore_records_a_broken_session_and_keeps_going(backed_up: SimpleNamespace) -> None:
    broken_dir = backed_up.repo.path / Path(
        session_rel_dir(backed_up.store.sqlite.get_session("edit-session"))
    )
    (broken_dir / "session.json").write_text("{not json")
    fresh = _fresh_store(backed_up.tmp, "restored")

    report = restore_backup(fresh, backed_up.repo.path)

    assert (report.imported, report.skipped) == (1, 0)
    assert len(report.errors) == 1
    assert "edit-session" in report.errors[0]["session"]
    assert fresh.sqlite.get_session("test-session-1") is not None
    assert fresh.sqlite.get_session("edit-session") is None


def test_restore_refuses_newer_format(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "sessions").mkdir(parents=True)
    write_manifest(repo, 0)
    manifest = json.loads((repo / "manifest.json").read_text())
    manifest["format"] = 2
    (repo / "manifest.json").write_text(json.dumps(manifest))
    fresh = _fresh_store(tmp_path, "restored")

    with pytest.raises(ValueError):
        restore_backup(fresh, repo)
    assert not (fresh.data_dir / "backup-state.json").exists()


def test_restore_refuses_a_directory_that_is_not_a_backup(tmp_path: Path) -> None:
    (tmp_path / "nothing").mkdir()
    fresh = _fresh_store(tmp_path, "restored")
    with pytest.raises(ValueError):
        restore_backup(fresh, tmp_path / "nothing")


def test_iter_backup_sessions_sorted_and_tolerant(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    b = repo / "sessions" / "claude" / "2026" / "02" / "b"
    a = repo / "sessions" / "claude" / "2026" / "01" / "a"
    b.mkdir(parents=True)
    a.mkdir(parents=True)
    (a / "session.json").write_text(json.dumps({"session_id": "a", "parts": ["transcript.jsonl"]}))
    (b / "session.json").write_text("garbage")

    found = list(iter_backup_sessions(repo))

    assert [p for p, _ in found] == [a, b]
    assert found[0][1]["session_id"] == "a"
    assert found[1][1] == {}


def test_materialize_transcript_single_and_parts(tmp_path: Path) -> None:
    session_dir = tmp_path / "s"
    session_dir.mkdir()
    (session_dir / "transcript.jsonl").write_text('{"a":1}\n')
    single = materialize_transcript(
        session_dir, {"session_id": "s", "parts": ["transcript.jsonl"]}, tmp_path / "work"
    )
    assert single == session_dir / "transcript.jsonl"

    (session_dir / "transcript.part-0001.jsonl").write_bytes(b'{"a":1}\n')
    (session_dir / "transcript.part-0002.jsonl").write_bytes(b'{"b":2}\n')
    meta = {
        "session_id": "codex:x/y",
        "parts": ["transcript.part-0001.jsonl", "transcript.part-0002.jsonl"],
    }
    joined = materialize_transcript(session_dir, meta, tmp_path / "work")
    assert joined.parent == tmp_path / "work"
    assert joined.read_bytes() == b'{"a":1}\n{"b":2}\n'
    shutil.rmtree(tmp_path / "work")


# ─── CLI ──────────────────────────────────────────────────────────────────────


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def test_restore_cli_from_remote_and_hint(
    runner: CliRunner, backed_up: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(backed_up.tmp))
    fresh_dir = backed_up.tmp / "fresh"

    result = runner.invoke(
        app,
        ["restore", "--from", str(backed_up.bare), "--data-dir", str(fresh_dir), "--skip-analysis"],
    )

    assert result.exit_code == 0, result.output
    assert "2 session(s) imported" in result.output
    assert f"longhand backup init --remote {backed_up.bare}" in result.output
    assert (fresh_dir / "backup" / ".git").exists()
    fresh = _fresh_store(backed_up.tmp, "fresh")
    for sid in backed_up.ids:
        assert fresh.sqlite.get_session(sid) is not None

    again = runner.invoke(app, ["restore", "--data-dir", str(fresh_dir), "--skip-analysis"])
    assert again.exit_code == 0, again.output
    assert "2 already present" in again.output


def test_restore_cli_from_a_local_clone(runner: CliRunner, backed_up: SimpleNamespace) -> None:
    fresh_dir = backed_up.tmp / "fresh"

    result = runner.invoke(
        app,
        [
            "restore",
            "--from",
            str(backed_up.repo.path),
            "--data-dir",
            str(fresh_dir),
            "--skip-analysis",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "2 session(s) imported" in result.output
    assert not (fresh_dir / "backup").exists()  # used in place, no clone made


def test_restore_cli_without_a_repo_exits_one(runner: CliRunner, tmp_path: Path) -> None:
    result = runner.invoke(app, ["restore", "--data-dir", str(tmp_path / "empty")])
    assert result.exit_code == 1, result.output
    assert "--from" in result.output

    bad = runner.invoke(
        app, ["restore", "--from", "ext::sh -c id", "--data-dir", str(tmp_path / "empty")]
    )
    assert bad.exit_code == 1, bad.output


# ─── Review fixes I4 / I5 ─────────────────────────────────────────────────────


def test_restore_cli_fetches_an_existing_clone_with_the_same_origin(
    runner: CliRunner, backed_up: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(backed_up.tmp))
    fresh_dir = backed_up.tmp / "fresh"
    first = runner.invoke(
        app,
        ["restore", "--from", str(backed_up.bare), "--data-dir", str(fresh_dir), "--skip-analysis"],
    )
    assert first.exit_code == 0, first.output

    _ingest(backed_up.store, _session_file_for(backed_up.tmp, "s-late", "later"))
    run_backup(backed_up.store.sqlite, backed_up.store.data_dir)

    again = runner.invoke(
        app,
        ["restore", "--from", str(backed_up.bare), "--data-dir", str(fresh_dir), "--skip-analysis"],
    )
    assert again.exit_code == 0, again.output
    assert "1 session(s) imported" in again.output
    assert _fresh_store(backed_up.tmp, "fresh").sqlite.get_session("s-late") is not None


def test_restore_cli_refuses_an_existing_clone_with_another_origin(
    runner: CliRunner, backed_up: SimpleNamespace
) -> None:
    fresh_dir = backed_up.tmp / "fresh"
    GitRepo.init(fresh_dir / "backup", str(backed_up.tmp / "elsewhere.git"))

    result = runner.invoke(
        app,
        ["restore", "--from", str(backed_up.bare), "--data-dir", str(fresh_dir), "--skip-analysis"],
    )

    assert result.exit_code == 1, result.output
    assert "elsewhere.git" in result.output


def test_restore_reports_a_damaged_transcript_and_skips_it(backed_up: SimpleNamespace) -> None:
    damaged = backed_up.repo.path / Path(
        session_rel_dir(backed_up.store.sqlite.get_session("edit-session"))
    )
    with (damaged / "transcript.jsonl").open("ab") as fh:
        fh.write(b'{"type":"user","uuid":"injected"}\n')
    fresh = _fresh_store(backed_up.tmp, "restored")

    report = restore_backup(fresh, backed_up.repo.path)

    assert (report.imported, report.skipped) == (1, 0)
    assert len(report.errors) == 1
    assert "sha256" in report.errors[0]["error"]
    assert fresh.sqlite.get_session("edit-session") is None


def test_restore_reports_lines_the_parser_cannot_take(
    backed_up: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import longhand.parser as parser_mod

    monkeypatch.setattr(parser_mod, "MAX_LINE_LENGTH", 300)
    fresh = _fresh_store(backed_up.tmp, "restored")

    report = restore_backup(fresh, backed_up.repo.path)

    # One fixture keeps a short line and loses the long ones (reported); the other
    # has no line under the limit at all and becomes "no events" (reported too).
    assert report.imported == 1
    assert any("limit" in e["error"] for e in report.errors)
    assert any("no events" in e["error"] for e in report.errors)
    survivors = [sid for sid in ("test-session-1", "edit-session") if fresh.sqlite.get_session(sid)]
    assert len(survivors) == 1


# ─── Phase 5 finding: two sessions sharing one event id ───────────────────────


def test_restore_keeps_a_session_whose_only_event_another_session_owns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store keeps one row per event id. When two backed-up transcripts share
    an id (one real pair in the author's archive), the first import owns the row
    and a later one never takes it. A session left with no event of its own
    still gets a row and a state mark, and the next restore changes nothing."""
    from longhand.backup.export import export_session, write_manifest

    monkeypatch.setattr("longhand.parser.redaction_enabled", lambda: False)
    shared = "849aec6d-0000-4434-ae96-e89a35c6f898"

    def line(sid: str, uuid: str, ts: str, text: str, parent: str | None = None) -> str:
        return json.dumps(
            {
                "type": "user",
                "uuid": uuid,
                "parentUuid": parent,
                "sessionId": sid,
                "timestamp": ts,
                "cwd": "/Users/tester/p",
                "isSidechain": False,
                "message": {"role": "user", "content": text},
            }
        )

    first = tmp_path / "a-first.jsonl"  # July: imported second, its one id is taken
    first.write_text(line("a-first", shared, "2026-07-28T18:14:19.000Z", "lone line") + "\n")
    second = tmp_path / "b-second.jsonl"  # June: sorts first in the repo, owns the shared row
    second.write_text(
        line("b-second", "b-u1", "2026-06-01T09:00:00.000Z", "hello")
        + "\n"
        + line("b-second", shared, "2026-06-01T09:00:05.000Z", "same id again", "b-u1")
        + "\n"
    )
    # Two source stores, so each transcript keeps its own copy of the shared line.
    store_a = _fresh_store(tmp_path, "src-a")
    store_b = _fresh_store(tmp_path, "src-b")
    _ingest(store_a, first)
    _ingest(store_b, second)
    repo_root = tmp_path / "repo"
    for store, sid in ((store_a, "a-first"), (store_b, "b-second")):
        row = store.sqlite.get_session(sid)
        assert row is not None
        export_session(store.sqlite, row, repo_root)
    write_manifest(repo_root, 2)

    fresh = _fresh_store(tmp_path, "restored")
    first_pass = restore_backup(fresh, repo_root)

    assert (first_pass.imported, first_pass.errors) == (2, [])
    assert _event_count(fresh.sqlite, "a-first") == 0  # the row stays with b-second
    assert _event_count(fresh.sqlite, "b-second") == 2
    assert set(BackupState.load(fresh.data_dir).sessions) == {"a-first", "b-second"}

    second_pass = restore_backup(fresh, repo_root)
    assert (second_pass.imported, second_pass.skipped) == (0, 2)
    assert _event_count(fresh.sqlite, "b-second") == 2


# ─── The store decides, not the state file (#135) ─────────────────────────────


def _rows(sqlite: Any) -> dict[str, tuple[Any, ...]]:
    with sqlite.connect() as conn:
        return {
            r["event_id"]: tuple(r) for r in conn.execute("SELECT * FROM events ORDER BY event_id")
        }


def test_restore_refills_an_emptied_store_whose_state_file_survived(
    backed_up: SimpleNamespace,
) -> None:
    fresh = _fresh_store(backed_up.tmp, "crashed")
    shutil.copy(backed_up.store.data_dir / "backup-state.json", fresh.data_dir)

    report = restore_backup(fresh, backed_up.repo.path)

    assert (report.imported, report.skipped, report.errors) == (2, 0, [])
    assert _rows(fresh.sqlite).keys() == _rows(backed_up.store.sqlite).keys()


def test_restore_never_replaces_verbatim_rows_with_the_masked_copy(
    temp_store: Any, tmp_path: Path, bare_remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("longhand.parser.redaction_enabled", lambda: False)
    token = "ghp_" + "A" * 36
    _ingest(temp_store, _session_file_for(tmp_path, "secret", f"the key is {token}"))
    repo = GitRepo.init(tmp_path / "backup", str(bare_remote))
    BackupConfig(enabled=True, remote=str(bare_remote), path=str(repo.path)).save(
        temp_store.data_dir
    )
    assert run_backup(temp_store.sqlite, temp_store.data_dir).sessions_masked == 1
    (temp_store.data_dir / "backup-state.json").unlink()
    session_before = temp_store.sqlite.get_session("secret")
    rows_before = _rows(temp_store.sqlite)

    report = restore_backup(temp_store, repo.path)

    assert (report.imported, report.completed, report.skipped) == (0, 0, 1)
    assert _rows(temp_store.sqlite) == rows_before
    assert token in json.dumps(rows_before["secret-user-1"])
    assert temp_store.sqlite.get_session("secret") == session_before


def test_restore_adds_only_the_missing_part_of_a_session(backed_up: SimpleNamespace) -> None:
    store, sid = backed_up.store, "test-session-1"
    whole = _rows(store.sqlite)
    session_before = store.sqlite.get_session(sid)
    log_before = _ingestion_log(store.sqlite)
    pairs_before = _tool_pairs(store.sqlite)
    assert pairs_before
    with store.sqlite.connect() as conn:
        lost = [
            r[0]
            for r in conn.execute(
                "SELECT event_id FROM events WHERE session_id = ? AND event_type = 'tool_result'",
                (sid,),
            )
        ]
        assert lost
        conn.executemany("DELETE FROM events WHERE event_id = ?", [(i,) for i in lost])
        conn.execute("UPDATE tool_pairs SET result_event_id = NULL")
        conn.execute(
            "UPDATE sessions SET event_count = event_count - ? WHERE session_id = ?",
            (len(lost), sid),
        )

    report = restore_backup(store, backed_up.repo.path)

    assert (report.imported, report.completed, report.skipped) == (0, 1, 1)
    assert (report.events, report.errors) == (len(lost), [])
    assert _rows(store.sqlite) == whole
    assert _tool_pairs(store.sqlite) == pairs_before
    session = store.sqlite.get_session(sid)
    for key in ("transcript_path", "event_count", "started_at", "ended_at", "project_path"):
        assert session[key] == session_before[key], key
    # The original transcript's read position and pipeline stage are not ours to move.
    assert _ingestion_log(store.sqlite) == log_before
    # The next backup looks at the session again, and finds nothing to add.
    again = run_backup(store.sqlite, store.data_dir)
    assert (again.planned, again.added, again.grown) == (1, 0, 0)


def test_restore_matches_lines_whose_event_id_changed(
    temp_store: Any, tmp_path: Path, bare_remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``unk-<n>`` ids follow the line number of whichever parse made them."""
    monkeypatch.setattr("longhand.parser.redaction_enabled", lambda: False)
    path = _session_file_for(tmp_path, "renumbered", "hello")
    extra = {
        "type": "brand-new-entry",
        "sessionId": "renumbered",
        "timestamp": "2026-06-01T09:00:01.000Z",
        "note": "ghp_" + "B" * 36,
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(extra) + "\n")
    _ingest(temp_store, path)
    with temp_store.sqlite.connect() as conn:
        changed = conn.execute(
            "UPDATE events SET event_id = 'unk-77' WHERE event_id LIKE 'unk-%'"
        ).rowcount
    assert changed == 1
    repo = GitRepo.init(tmp_path / "backup", str(bare_remote))
    BackupConfig(enabled=True, remote=str(bare_remote), path=str(repo.path)).save(
        temp_store.data_dir
    )
    run_backup(temp_store.sqlite, temp_store.data_dir)
    before = _rows(temp_store.sqlite)

    report = restore_backup(temp_store, repo.path)

    assert (report.completed, report.skipped) == (0, 1)
    assert _rows(temp_store.sqlite) == before


def _tool_pairs(sqlite: Any) -> list[tuple[Any, ...]]:
    with sqlite.connect() as conn:
        return [tuple(r) for r in conn.execute("SELECT * FROM tool_pairs ORDER BY tool_use_id")]


def _ingestion_log(sqlite: Any) -> list[tuple[Any, ...]]:
    with sqlite.connect() as conn:
        return [
            tuple(r) for r in conn.execute("SELECT * FROM ingestion_log ORDER BY transcript_path")
        ]


def test_restore_hint_names_the_clones_own_remote(
    runner: CliRunner, backed_up: SimpleNamespace
) -> None:
    """#123: a restored config.json has no backup.remote, but the clone has an origin."""
    data_dir = backed_up.tmp / "new-machine"
    GitRepo.clone(str(backed_up.bare), data_dir / "backup")

    result = runner.invoke(app, ["restore", "--skip-analysis", "--data-dir", str(data_dir)])

    assert result.exit_code == 0, result.output
    assert f"longhand backup init --remote {backed_up.bare}" in result.output
    assert "<url>" not in result.output
