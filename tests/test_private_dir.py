"""Every path that can create the data directory makes it owner-only (#99)."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from longhand.private_dir import make_private_dir

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Windows has no POSIX modes")


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


@pytest.fixture(autouse=True)
def _ordinary_umask():
    previous = os.umask(0o022)
    yield
    os.umask(previous)


def _update_cache(data: Path) -> None:
    from longhand.update_check import _write_cache

    _write_cache(data, "9.9.9")


def _config_set(data: Path) -> None:
    from longhand.cli import app

    args = ["config", "--set", "hook.enabled=true", "--data-dir", str(data)]
    assert CliRunner().invoke(app, args).exit_code == 0


def _hook_log(data: Path) -> None:
    from longhand.setup_commands import _log_hook_error

    _log_hook_error(data, "boom")


def _backup_log(data: Path) -> None:
    from longhand.backup.service import log_line

    log_line(data, "hello")


def _sqlite(data: Path) -> None:
    from longhand.storage.sqlite_store import SQLiteStore

    SQLiteStore(data / "longhand.db")


def _vectors(data: Path) -> None:
    from longhand.storage.vector_store import VectorStore

    VectorStore(data / "chroma")


def _codex(data: Path) -> None:
    from longhand.codex import CodexArchiveStore

    CodexArchiveStore(data)


@pytest.mark.parametrize(
    "first_writer",
    [_update_cache, _config_set, _hook_log, _backup_log, _sqlite, _vectors, _codex],
)
def test_whoever_creates_the_data_dir_first_makes_it_private(
    tmp_path: Path, first_writer: Callable[[Path], None]
) -> None:
    data = tmp_path / "fresh" / ".longhand"
    first_writer(data)
    assert _mode(data) == 0o700


def test_make_private_dir_leaves_existing_parents_alone(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    make_private_dir(shared / "a" / "b")
    make_private_dir(shared / "a" / "b")
    assert [_mode(p) for p in (shared, shared / "a", shared / "a" / "b")] == [0o755, 0o700, 0o700]


@pytest.mark.parametrize(("is_default", "expected"), [(True, 0o700), (False, 0o755)])
def test_opening_the_store_tightens_only_the_default_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, is_default: bool, expected: int
) -> None:
    from longhand.storage import LonghandStore, store

    data = tmp_path / ".longhand"
    data.mkdir()
    if is_default:
        monkeypatch.setattr(store, "DEFAULT_DATA_DIR", data)
    LonghandStore(data)
    assert _mode(data) == expected
