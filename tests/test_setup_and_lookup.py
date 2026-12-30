"""Session lookup by prefix, `config --edit`, and where Claude's own configs are found."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from longhand import setup_commands
from longhand.cli import app
from longhand.setup_commands import _claude_code_mcp_source, _claude_desktop_config_path

runner = CliRunner()


# ─── Session prefixes (#104) ──────────────────────────────────────────────────


@pytest.fixture
def crowded_store(tmp_path: Path, sample_session_file: Path) -> Path:
    """The sample session, older than 1,000 others."""
    from longhand.parser import JSONLParser
    from longhand.storage import LonghandStore

    store = LonghandStore(tmp_path / "store")
    parser = JSONLParser(sample_session_file)
    events = list(parser.parse_events())
    store.ingest_session(parser.build_session(events), events, run_analysis=False)
    with store.sqlite.connect() as conn:
        conn.executemany(
            "INSERT INTO sessions (session_id, transcript_path, started_at, ended_at, ingested_at)"
            " VALUES (?, '', '2099-01-01T00:00:00+00:00', '2099-01-01T00:00:00+00:00', '')",
            [(f"newer-{n}",) for n in range(1000)],
        )
    return store.data_dir


@pytest.mark.parametrize(
    "command",
    [
        ["timeline", "test-sess"],
        ["export", "test-sess"],
        ["status", "--session", "test-sess"],
        ["search", "bug", "--session", "test-sess"],
        ["replay", "test-sess", "/no/such/file"],
    ],
)
def test_a_session_older_than_the_newest_thousand_is_found(
    crowded_store: Path, command: list[str]
) -> None:
    result = runner.invoke(app, [*command, "--data-dir", str(crowded_store)])
    assert result.exit_code == 0, result.output
    assert "matching" not in result.output


def test_search_in_an_unknown_session_does_not_search_everything(crowded_store: Path) -> None:
    result = runner.invoke(
        app, ["search", "bug", "--session", "nope", "--data-dir", str(crowded_store)]
    )
    assert result.exit_code == 1
    assert "No session matching: nope" in result.output


# ─── config --edit (#96) ──────────────────────────────────────────────────────


def _editor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writes: str) -> None:
    script = tmp_path / "editor.py"
    script.write_text(f"import sys; open(sys.argv[1], 'w').write({writes!r})")
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.setenv("EDITOR", f'"{sys.executable}" "{script}"')


@pytest.mark.skipif(sys.platform == "win32", reason="quoting of $EDITOR differs")
def test_config_edit_opens_the_selected_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "relocated"
    _editor(tmp_path, monkeypatch, '{"hook": {"max_episodes": 7}}')
    result = runner.invoke(app, ["config", "--edit", "--data-dir", str(data)])
    assert result.exit_code == 0, result.output
    assert json.loads((data / "config.json").read_text())["hook"]["max_episodes"] == 7
    assert "7" in result.output


@pytest.mark.skipif(sys.platform == "win32", reason="quoting of $EDITOR differs")
def test_config_edit_reports_broken_json_and_set_keeps_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = '{"redact": {"enabled": true},}'
    _editor(tmp_path, monkeypatch, broken)
    edit = runner.invoke(app, ["config", "--edit", "--data-dir", str(tmp_path)])
    assert edit.exit_code == 1
    assert "is not a valid JSON object" in edit.output

    # --set used to start over from {} here and drop every other setting.
    args = ["config", "--set", "hook.enabled=true", "--data-dir", str(tmp_path)]
    assert runner.invoke(app, args).exit_code == 1
    assert (tmp_path / "config.json").read_text() == broken


# ─── Claude Desktop (#105) ────────────────────────────────────────────────────


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for name in ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


@pytest.mark.parametrize(
    ("platform", "folder"),
    [
        ("darwin", "Library/Application Support/Claude"),
        ("win32", "AppData/Roaming/Claude"),
        ("linux", ".config/Claude"),
    ],
)
def test_desktop_config_path_per_platform(
    fake_home: Path, monkeypatch: pytest.MonkeyPatch, platform: str, folder: str
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    assert _claude_desktop_config_path() == fake_home / folder / "claude_desktop_config.json"


def test_desktop_config_path_follows_the_environment(
    fake_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APPDATA", str(fake_home / "roam"))
    monkeypatch.setenv("LOCALAPPDATA", str(fake_home / "local"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / "xdg"))
    monkeypatch.setattr(sys, "platform", "linux")
    assert _claude_desktop_config_path().parent == fake_home / "xdg" / "Claude"
    monkeypatch.setattr(sys, "platform", "win32")
    assert _claude_desktop_config_path().parent == fake_home / "roam" / "Claude"
    packaged = fake_home / "local/Packages/Claude_abc123/LocalCache/Roaming/Claude"
    packaged.mkdir(parents=True)
    assert _claude_desktop_config_path().parent == packaged


def test_mcp_install_writes_nothing_without_claude_desktop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "Claude" / "claude_desktop_config.json"
    monkeypatch.setattr(setup_commands, "CLAUDE_DESKTOP_CONFIG_PATH", target)
    monkeypatch.setattr(sys, "platform", "linux")

    missing = runner.invoke(app, ["mcp", "install"])
    assert missing.exit_code == 1
    assert "Claude Desktop not found" in missing.output
    assert not target.parent.exists()

    target.parent.mkdir()
    target.write_text(json.dumps({"mcpServers": {"café": {}}}, ensure_ascii=False), "utf-8")
    assert runner.invoke(app, ["mcp", "install"]).exit_code == 0
    assert set(json.loads(target.read_text("utf-8"))["mcpServers"]) == {"café", "longhand"}


# ─── Claude Code (#100) ───────────────────────────────────────────────────────


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def test_doctor_recognizes_every_way_claude_code_gets_the_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.chdir(project)
    server = {"mcpServers": {"longhand": {}}}
    assert _claude_code_mcp_source(home) is None

    _write(home / ".claude.json", {"projects": {"/a": server, "/b": {"mcpServers": {}}, "/c": 1}})
    assert "1 project(s) only" in (_claude_code_mcp_source(home) or "")

    _write(project / ".mcp.json", server)
    assert "this project's .mcp.json" in (_claude_code_mcp_source(home) or "")

    key = "longhand@some-marketplace"
    _write(home / ".claude/plugins/installed_plugins.json", {"version": 2, "plugins": {key: [{}]}})
    assert _claude_code_mcp_source(home) == "provided by the Longhand plugin"
    _write(home / ".claude/settings.json", {"enabledPlugins": {key: False}})
    assert "plugin" not in (_claude_code_mcp_source(home) or "")

    _write(home / ".claude.json", server)
    assert _claude_code_mcp_source(home) == "installed"


def test_doctor_survives_configs_of_the_wrong_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _write(tmp_path / ".claude.json", ["not", "an", "object"])
    _write(tmp_path / ".claude/plugins/installed_plugins.json", {"plugins": ["x"]})
    (tmp_path / ".mcp.json").write_bytes(b"\xff\xfe not json")
    assert _claude_code_mcp_source(tmp_path) is None
