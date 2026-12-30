"""Restore the archive from a backup repository.

The contract is the lines, not the rows: every exported transcript is parsed
again by the current parser (``JSONLParser`` reads Claude Code transcripts and
Codex rollouts alike), so a restored store is the current parser's view of the
record, exactly as ``analyze --all`` re-extracts with the current extractors.
Vectors and derived analysis are rebuilt by the ingest pipeline; the backup
never held them.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from longhand.backup.export import (
    BACKUP_FORMAT,
    MANIFEST_FILENAME,
    SESSION_META_FILENAME,
    SESSIONS_DIR,
    iter_session_lines,
    mask_line,
    read_manifest,
    read_session_json,
    session_dir_name,
)
from longhand.backup.service import CONFIG_FILENAME, CONFIG_NAMESPACE
from longhand.backup.state import BackupState, SessionMark, session_marks
from longhand.parser import JSONLParser
from longhand.private_dir import make_private_dir

if TYPE_CHECKING:
    from longhand.storage import LonghandStore
    from longhand.types import Event, Session

WORK_DIRNAME = "backup-restore"

Progress = Callable[[str], None]


@dataclass
class RestoreReport:
    imported: int = 0
    completed: int = 0
    skipped: int = 0
    events: int = 0
    errors: list[dict[str, str]] = field(default_factory=list)
    config_copied: bool = False


def iter_backup_sessions(repo_root: Path) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Every ``sessions/**/session.json`` in path order; an unreadable one yields ``{}``."""
    sessions_dir = repo_root / SESSIONS_DIR
    if not sessions_dir.is_dir():
        return
    for meta_path in sorted(sessions_dir.rglob(SESSION_META_FILENAME)):
        try:
            meta = read_session_json(meta_path.parent)
        except (OSError, ValueError):
            meta = {}
        yield meta_path.parent, meta


def _part_path(session_dir: Path, part: str) -> Path:
    path = session_dir / part
    if path.resolve().parent != session_dir.resolve():
        raise ValueError(f"part {part!r} is not inside the session directory")
    return path


def materialize_transcript(session_dir: Path, meta: dict[str, Any], work_dir: Path) -> Path:
    """The file to parse: the single part itself, or the parts joined under ``work_dir``."""
    parts = [str(p) for p in meta.get("parts") or []]
    if not parts:
        raise ValueError("session.json lists no parts")
    if len(parts) == 1:
        return _part_path(session_dir, parts[0])
    make_private_dir(work_dir)
    name = session_dir_name(str(meta.get("session_id") or session_dir.name))
    target = work_dir / f"{name}.jsonl"
    with target.open("wb") as out:
        for part in parts:
            with _part_path(session_dir, part).open("rb") as src:
                shutil.copyfileobj(src, out)
    return target


def check_transcript(session_dir: Path, meta: dict[str, Any]) -> tuple[bool, int]:
    """Stream the parts once: does their sha256 match ``session.json``, and how many
    lines are longer than the parser will take (those are skipped on ingest)."""
    import longhand.parser as parser_mod

    digest = hashlib.sha256()
    oversized = 0
    limit = parser_mod.MAX_LINE_LENGTH
    for part in [str(p) for p in meta.get("parts") or []]:
        with _part_path(session_dir, part).open("rb") as fh:
            for raw in fh:
                digest.update(raw)
                if len(raw) > limit and len(raw.decode("utf-8", "replace").rstrip("\n")) > limit:
                    oversized += 1
    expected = meta.get("sha256")
    return (not isinstance(expected, str) or digest.hexdigest() == expected), oversized


def copy_config_if_absent(repo_root: Path, data_dir: Path) -> bool:
    """Bring ``config.json`` over when this data dir has none; the backup namespace stays behind."""
    source = repo_root / CONFIG_FILENAME
    target = data_dir / CONFIG_FILENAME
    if target.exists() or not source.is_file():
        return False
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    data.pop(CONFIG_NAMESPACE, None)  # the old machine's clone path and switch do not carry over
    make_private_dir(data_dir)
    target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return True


def _check_backup(repo_root: Path) -> None:
    manifest = read_manifest(repo_root)
    if manifest is None and not (repo_root / SESSIONS_DIR).is_dir():
        raise ValueError(
            f"{repo_root} is not a Longhand backup "
            f"(no {MANIFEST_FILENAME} and no {SESSIONS_DIR}/ directory)"
        )
    if manifest is not None:
        fmt = manifest.get("format", BACKUP_FORMAT)
        if isinstance(fmt, int) and fmt > BACKUP_FORMAT:
            raise ValueError(
                f"this backup is format {fmt}; this Longhand reads up to format "
                f"{BACKUP_FORMAT}. Upgrade Longhand, then restore."
            )


def _line_key(raw_json: str) -> bytes:
    """A line's identity whether or not its secrets are masked."""
    return hashlib.sha256(mask_line(raw_json)[0].encode("utf-8")).digest()


def missing_events(store: LonghandStore, session_id: str, events: list[Event]) -> list[Event]:
    """The parsed events the store does not hold, by event id and then by line.

    An id the store already has is never missing, whichever session owns the
    row: writing it again would replace what is there. The line check covers
    ids that come out differently on a second parse (``unk-<n>`` numbering, a
    ``#1`` suffix); the repository's lines are usually masked and the store's
    are not, so both sides are compared masked.
    """
    held_ids = store.sqlite.existing_event_ids([e.event_id for e in events])
    candidates = [e for e in events if e.event_id not in held_ids]
    if not candidates:
        return []
    held_lines = {_line_key(line) for line in iter_session_lines(store.sqlite, session_id)}
    if not held_lines:
        return candidates
    return [e for e in candidates if _line_key(json.dumps(e.raw)) not in held_lines]


def _add_to_session(
    store: LonghandStore,
    row: dict[str, Any],
    part: Session,
    events: list[Event],
    missing: list[Event],
    *,
    run_analysis: bool,
) -> None:
    """Add ``missing`` to a session the store holds in part, leaving its rows alone.

    Not ``ingest_session``: that would point the session at the clone, or log
    the original transcript as read to its end when it was not.
    ``part`` is the summary of ``missing`` alone; ``events`` is the whole copy.
    """
    session_id = row["session_id"]
    store.sqlite.insert_events(missing)
    store.vectors.add_events(missing)

    loaded = store.load_session_from_db(row)
    assert loaded is not None  # missing is never empty here
    session, held = loaded
    touched = {e.tool_use_id for e in missing if e.tool_use_id}
    store.sqlite.upsert_tool_pairs(
        store.sqlite.build_tool_pairs_from_events([e for e in held if e.tool_use_id in touched])
    )
    added = {e.event_id for e in missing}
    store.sqlite.insert_git_operations(
        [op for op in store._extract_git_operations(session_id, events) if op["event_id"] in added]
    )

    for name in (
        "event_count",
        "user_message_count",
        "assistant_message_count",
        "tool_call_count",
        "file_edit_count",
    ):
        setattr(session, name, (row.get(name) or 0) + getattr(part, name))
    # The epoch stands for "no timestamp" and never widens a session.
    starts = [t for t in (session.started_at, part.started_at) if t.timestamp() > 0]
    session.started_at = min(starts, default=session.started_at)
    session.ended_at = max(session.ended_at, part.ended_at)
    store.sqlite.upsert_session(session)

    if run_analysis:
        # analyze_session stamps the transcript 'analyzed'. How far the original
        # file got through the pipeline is not something a restore can say.
        stage = store.sqlite.analysis_stages().get(session.transcript_path)
        store.analyze_session(session, held)
        if stage is not None:
            store.sqlite.set_analysis_stage(session.transcript_path, stage)


def restore_backup(
    store: LonghandStore,
    repo_root: Path,
    *,
    skip_analysis: bool = False,
    progress: Progress | None = None,
) -> RestoreReport:
    """Import what the repository holds and this store does not.

    The store decides, not ``backup-state.json``: a session it lacks is
    imported, one it holds in part gets the missing events, one it holds in
    full is skipped. A row that is already there is never replaced, so the
    repository's masked copy cannot overwrite verbatim text. One broken session
    is recorded in ``errors`` and never aborts the rest. Raises ``ValueError`` when the
    directory is not a backup or is a newer format, ``RuntimeError`` when
    another ingest holds the lock.
    """
    from longhand.recall.project_fallback import (
        claim_ingest_lock_with_wait,
        release_ingest_lock,
    )

    say: Progress = progress or (lambda message: None)
    repo_root = Path(repo_root)
    _check_backup(repo_root)
    if not claim_ingest_lock_with_wait(
        store, on_wait=lambda: say("waiting for a running ingest to finish")
    ):
        raise RuntimeError("another Longhand ingest is running; try again shortly")

    report = RestoreReport()
    work_dir = store.data_dir / WORK_DIRNAME
    shutil.rmtree(work_dir, ignore_errors=True)
    try:
        state = BackupState.load(store.data_dir)
        imported: dict[str, str] = {}
        entries = list(iter_backup_sessions(repo_root))
        for index, (session_dir, meta) in enumerate(entries, 1):
            label = str(session_dir.relative_to(repo_root))
            session_id = meta.get("session_id")
            sha = meta.get("sha256")
            if not isinstance(session_id, str) or not session_id or not meta.get("parts"):
                report.errors.append(
                    {"session": label, "error": "unreadable session.json (no session_id or parts)"}
                )
                continue
            try:
                intact, oversized = check_transcript(session_dir, meta)
                if not intact:
                    raise ValueError("transcript does not match session.json sha256 (damaged copy)")
                path = materialize_transcript(session_dir, meta, work_dir)
                try:
                    parser = JSONLParser(path)
                    events = list(parser.parse_events())
                    if not events:
                        raise ValueError("no events the current parser keeps")
                    session = parser.build_session(events)
                    row = store.sqlite.get_session(session.session_id)
                    missing = missing_events(store, session.session_id, events)
                    if row is None:
                        session.transcript_path = str(session_dir / str(meta["parts"][0]))
                        store.ingest_session(session, missing, run_analysis=not skip_analysis)
                    elif missing:
                        _add_to_session(
                            store,
                            row,
                            parser.build_session(missing),
                            events,
                            missing,
                            run_analysis=not skip_analysis,
                        )
                finally:
                    if path.parent == work_dir:
                        path.unlink(missing_ok=True)
            except Exception as exc:
                report.errors.append(
                    {"session": f"{session_id} ({label})", "error": f"{type(exc).__name__}: {exc}"}
                )
                continue
            if oversized:
                report.errors.append(
                    {
                        "session": f"{session_id} ({label})",
                        "error": (
                            f"{oversized} line(s) over the parser's line-length limit were not "
                            "restored; the rest of the session was"
                        ),
                    }
                )
            report.events += len(missing)
            if row is None:
                report.imported += 1
                if isinstance(sha, str) and sha:
                    imported[session.session_id] = sha
            elif missing:
                # Not marked as backed up: the store may hold lines the
                # repository lacks, and the next backup has to look.
                report.completed += 1
            else:
                report.skipped += 1
            say(f"{index}/{len(entries)} {session_id}: {len(missing)} events added")
        if imported:
            marks = session_marks(store.sqlite)
            for session_id, sha in imported.items():
                mark = marks.get(session_id)
                if mark is None:
                    # Every event id of this session already belonged to another
                    # one (the store keeps one row per id), so it has no events of
                    # its own. Its session row and this mark still record it.
                    row = store.sqlite.get_session(session_id)
                    ingested = row.get("ingested_at") if row else None
                    mark = SessionMark(
                        event_count=0,
                        last_event_timestamp=None,
                        ingested_at=str(ingested) if ingested else None,
                    )
                state.sessions[session_id] = replace(mark, sha256=sha)
            state.save(store.data_dir)
        report.config_copied = copy_config_if_absent(repo_root, store.data_dir)
    finally:
        release_ingest_lock(store)
        shutil.rmtree(work_dir, ignore_errors=True)
    return report
