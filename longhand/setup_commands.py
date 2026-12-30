"""
Setup/install commands for Longhand.

Wires Longhand into Claude Code (hook) and Claude Desktop (MCP), provides
a single-session ingest command for the hook to call, and a doctor command
for diagnostics.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from longhand.parser import JSONLParser, discover_sessions
from longhand.private_dir import make_private_dir
from longhand.storage import LonghandStore
from longhand.timeutil import utcnow

console = Console()


CLAUDE_SETTINGS_PATH = Path.home() / ".claude" / "settings.json"


def _claude_desktop_config_path() -> Path:
    """Where Claude Desktop reads its config on this OS."""
    name = "claude_desktop_config.json"
    home = Path.home()
    if sys.platform == "win32":
        # The packaged (MSIX) app is given a private copy of %APPDATA%; a file
        # written to the real one is never read.
        local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
        packaged = sorted(local.glob("Packages/Claude_*/LocalCache/Roaming/Claude"))
        if packaged:
            return packaged[0] / name
        return Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming") / "Claude" / name
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Claude" / name
    return Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "Claude" / name


CLAUDE_DESKTOP_CONFIG_PATH = _claude_desktop_config_path()
# `mcp install` writes Claude Desktop's config only; Claude Code registers the
# server with its own CLI (or gets it from the plugin). setup and doctor both
# print this, so it lives in one place.
CLAUDE_CODE_MCP_ADD = "claude mcp add longhand -s user -- longhand mcp-server"


def _backup(path: Path) -> Path | None:
    if not path.exists():
        return None
    backup = path.with_suffix(path.suffix + ".longhand-backup")
    shutil.copy2(path, backup)
    return backup


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def _save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


# ─── Hook install ──────────────────────────────────────────────────────────


def _wrap_hook_command(command: str, matcher: str = "") -> dict:
    """Build a hook entry in Claude Code's expected schema.

    Claude Code requires:
        {
            "matcher": "<tool name or empty>",
            "hooks": [
                {"type": "command", "command": "..."}
            ]
        }
    """
    return {
        "matcher": matcher,
        "hooks": [{"type": "command", "command": command}],
    }


def _hook_executable() -> str:
    path = shutil.which("longhand")
    argv = [path] if path else [sys.executable, "-m", "longhand"]
    return subprocess.list2cmdline(argv) if sys.platform == "win32" else shlex.join(argv)


def _matches_hook(command: str, needle: str) -> bool:
    # Accept both installed executables and the python -m longhand fallback.
    # Match a whole basename so other-longhand.exe is never ours to remove.
    if needle.startswith("longhand "):
        action = re.escape(needle.removeprefix("longhand "))
        return bool(
            re.search(
                rf"""(?:^|[/\\\s'"])(?i:longhand(?:\.exe)?)['"]?\s+{action}(?=\s|$)""",
                command,
            )
        )
    return needle in command


def _entry_contains_command(entry: dict, needle: str) -> bool:
    """Check if a hook entry (in either flat or wrapped format) contains a command substring."""
    if not isinstance(entry, dict):
        return False
    # Wrapped format
    inner = entry.get("hooks")
    if isinstance(inner, list):
        for h in inner:
            if isinstance(h, dict) and _matches_hook(h.get("command") or "", needle):
                return True
    # Flat (legacy) format
    if _matches_hook(entry.get("command") or "", needle):
        return True
    return False


def _hook_command_is_stale(entry: dict) -> bool:
    """Detect the v≤0.5.1 SessionEnd hook command that relied on the
    `$CLAUDE_TRANSCRIPT_PATH` env var. Modern Claude Code passes hook data via
    stdin JSON, so that command silently fails on every session end.
    """
    inner = entry.get("hooks")
    if isinstance(inner, list):
        for h in inner:
            cmd = (h.get("command") if isinstance(h, dict) else "") or ""
            if _matches_hook(cmd, "longhand ingest-session") and "$CLAUDE_TRANSCRIPT_PATH" in cmd:
                return True
    cmd = entry.get("command") or ""
    if _matches_hook(cmd, "longhand ingest-session") and "$CLAUDE_TRANSCRIPT_PATH" in cmd:
        return True
    return False


def hook_install() -> None:
    """Install/upgrade the SessionEnd + Stop hooks in ~/.claude/settings.json.

    SessionEnd runs full ingest with analysis when a session closes. Stop
    fires once per assistant turn and runs the cheap live-tail ingest, so
    in-progress sessions are queryable and crashes don't lose work.
    """
    settings = _load_json(CLAUDE_SETTINGS_PATH)
    backup = _backup(CLAUDE_SETTINGS_PATH)

    longhand_bin = _hook_executable()
    # Bare commands — both read `transcript_path` from stdin JSON.
    session_end_cmd = f"{longhand_bin} ingest-session"
    stop_cmd = f"{longhand_bin} ingest-live"

    hooks = settings.setdefault("hooks", {})
    session_end = hooks.setdefault("SessionEnd", [])
    stop = hooks.setdefault("Stop", [])

    # Auto-upgrade stale pre-0.5.2 SessionEnd hooks that still reference
    # $CLAUDE_TRANSCRIPT_PATH (which modern Claude Code never sets).
    upgraded = 0
    for entry in session_end:
        if _hook_command_is_stale(entry):
            inner = entry.get("hooks")
            if isinstance(inner, list):
                for h in inner:
                    if isinstance(h, dict) and "$CLAUDE_TRANSCRIPT_PATH" in (
                        h.get("command") or ""
                    ):
                        h["command"] = session_end_cmd
                        upgraded += 1
            elif "$CLAUDE_TRANSCRIPT_PATH" in (entry.get("command") or ""):
                entry["command"] = session_end_cmd
                upgraded += 1

    session_end_present = any(
        _entry_contains_command(h, "longhand ingest-session") for h in session_end
    )
    stop_present = any(_entry_contains_command(h, "longhand ingest-live") for h in stop)

    added: list[str] = []
    if not session_end_present:
        session_end.append(_wrap_hook_command(session_end_cmd))
        added.append("SessionEnd")
    if not stop_present:
        stop.append(_wrap_hook_command(stop_cmd))
        added.append("Stop")

    if not added and not upgraded:
        console.print("[yellow]Longhand hooks already installed.[/yellow]")
        return

    _save_json(CLAUDE_SETTINGS_PATH, settings)

    if upgraded and not added:
        console.print(
            Panel.fit(
                f"[green]✓[/green] Upgraded {upgraded} stale SessionEnd hook(s)\n"
                f"[dim]Config:[/dim] {CLAUDE_SETTINGS_PATH}\n"
                f"[dim]Backup:[/dim] {backup or 'n/a'}",
                title="Hook upgraded",
                border_style="green",
            )
        )
        return

    body = []
    if added:
        body.append(f"[green]✓[/green] Installed hook(s): [bold]{', '.join(added)}[/bold]")
    if upgraded:
        body.append(f"[green]✓[/green] Upgraded {upgraded} stale SessionEnd hook(s)")
    body.append(f"[dim]Config:[/dim] {CLAUDE_SETTINGS_PATH}")
    body.append(f"[dim]Backup:[/dim] {backup or 'n/a'}")
    body.append("")
    body.append(
        "SessionEnd runs the full ingest. Stop runs a cheap live-tail every\n"
        "assistant turn so in-progress sessions stay queryable."
    )

    console.print(Panel.fit("\n".join(body), title="Hook installed", border_style="green"))


def prompt_hook_install() -> None:
    """Install the UserPromptSubmit hook for auto-context injection."""
    settings = _load_json(CLAUDE_SETTINGS_PATH)
    backup = _backup(CLAUDE_SETTINGS_PATH)

    longhand_bin = _hook_executable()
    command = f"{longhand_bin} __prompt-hook-run"

    hooks = settings.setdefault("hooks", {})
    user_prompt = hooks.setdefault("UserPromptSubmit", [])

    if any(_entry_contains_command(h, "__prompt-hook-run") for h in user_prompt):
        console.print("[yellow]Longhand prompt hook already installed.[/yellow]")
        return

    user_prompt.append(_wrap_hook_command(command))
    _save_json(CLAUDE_SETTINGS_PATH, settings)

    console.print(
        Panel.fit(
            f"[green]✓[/green] Installed UserPromptSubmit hook\n"
            f"[dim]Config:[/dim] {CLAUDE_SETTINGS_PATH}\n"
            f"[dim]Backup:[/dim] {backup or 'n/a'}\n\n"
            f"Longhand will now auto-inject relevant past context into your "
            f"Claude Code prompts when there's a strong match. Quiet by default —\n"
            f"only injects when relevance is high.",
            title="Prompt hook installed",
            border_style="green",
        )
    )


def prompt_hook_uninstall() -> None:
    """Remove the UserPromptSubmit hook."""
    if not CLAUDE_SETTINGS_PATH.exists():
        console.print("[yellow]No Claude settings file found.[/yellow]")
        return

    settings = _load_json(CLAUDE_SETTINGS_PATH)
    hooks = settings.get("hooks", {})
    user_prompt = hooks.get("UserPromptSubmit", [])

    filtered = [h for h in user_prompt if not _entry_contains_command(h, "__prompt-hook-run")]

    if len(filtered) == len(user_prompt):
        console.print("[yellow]Longhand prompt hook was not installed.[/yellow]")
        return

    if filtered:
        hooks["UserPromptSubmit"] = filtered
    else:
        hooks.pop("UserPromptSubmit", None)

    _backup(CLAUDE_SETTINGS_PATH)
    _save_json(CLAUDE_SETTINGS_PATH, settings)
    console.print("[green]✓[/green] Removed UserPromptSubmit hook")


_HOOK_STDIN_MAX_BYTES = 256 * 1024  # 256KB — Claude Code prompts never exceed this
_HOOK_PROMPT_MAX_LEN = 8000  # Cap the prompt we pass to the recall pipeline

# Configurable hook behavior — users can override via ~/.longhand/config.json
_DEFAULT_HOOK_CONFIG = {
    "min_relevance": 2.5,  # Minimum relevance score to inject (higher = less noise)
    "max_inject_chars": 2000,  # Max characters injected into prompt
    "max_episodes": 2,  # Max episodes to consider
    "enabled": True,  # Set to false to disable without uninstalling
}


def _load_hook_config(data_dir: Path | None = None) -> dict:
    """Load hook configuration from the selected store, falling back to defaults."""
    import json as _json

    from longhand.storage.store import resolve_data_dir

    config_path = resolve_data_dir(data_dir) / "config.json"
    config = dict(_DEFAULT_HOOK_CONFIG)
    try:
        if config_path.exists():
            user = _json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(user, dict) and "hook" in user:
                for k, v in user["hook"].items():
                    if k in config:
                        config[k] = v
    except Exception:
        pass
    return config


def run_prompt_hook() -> None:
    """Read stdin JSON, run longhand context, and emit hookSpecificOutput JSON.

    This is what the hook actually invokes. Designed to be silent and fail-safe
    so it can never break Claude Code.
    """
    import io as _io
    import json as _json

    try:
        # Bounded read — never accept more than 256KB of stdin
        raw = sys.stdin.read(_HOOK_STDIN_MAX_BYTES + 1)
        if len(raw) > _HOOK_STDIN_MAX_BYTES:
            print("{}")
            return
        if not raw.strip():
            print("{}")
            return

        data = _json.loads(raw)
        if not isinstance(data, dict):
            print("{}")
            return

        prompt = data.get("prompt") or ""

        if not isinstance(prompt, str) or len(prompt.strip()) < 12:
            print("{}")
            return

        # Load user-configurable hook settings
        hook_config = _load_hook_config()

        if not hook_config.get("enabled", True):
            print("{}")
            return

        # Cap prompt length before recall — protects against pathological queries
        if len(prompt) > _HOOK_PROMPT_MAX_LEN:
            prompt = prompt[:_HOOK_PROMPT_MAX_LEN]

        # Capture context output
        import contextlib

        from longhand.cli._commands import context as context_cmd

        captured = _io.StringIO()
        with contextlib.redirect_stdout(captured):
            try:
                context_cmd(
                    query=prompt,
                    max_episodes=hook_config.get("max_episodes", 2),
                    min_relevance=hook_config.get("min_relevance", 2.5),
                    project=None,
                    silent_if_empty=True,
                    data_dir=None,
                )
            except SystemExit:
                pass
            except Exception:
                pass

        injected = captured.getvalue().strip()

        # Cap injection size to limit token usage
        max_inject = hook_config.get("max_inject_chars", 2000)
        if len(injected) > max_inject:
            injected = injected[:max_inject] + "\n[... capped at " + str(max_inject) + " chars]"

        if not injected:
            print("{}")
            return

        # Emit hookSpecificOutput JSON for Claude Code to inject
        output = {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": injected,
            }
        }
        print(_json.dumps(output))
    except Exception:
        # Hooks must NEVER crash the parent process
        print("{}")


def hook_uninstall() -> None:
    """Remove the SessionEnd and Stop hooks from ~/.claude/settings.json."""
    if not CLAUDE_SETTINGS_PATH.exists():
        console.print("[yellow]No Claude settings file found.[/yellow]")
        return

    settings = _load_json(CLAUDE_SETTINGS_PATH)
    hooks = settings.get("hooks", {})

    removed: list[str] = []

    session_end = hooks.get("SessionEnd", [])
    filtered = [h for h in session_end if not _entry_contains_command(h, "longhand ingest-session")]
    if len(filtered) != len(session_end):
        if filtered:
            hooks["SessionEnd"] = filtered
        else:
            hooks.pop("SessionEnd", None)
        removed.append("SessionEnd")

    stop = hooks.get("Stop", [])
    filtered_stop = [h for h in stop if not _entry_contains_command(h, "longhand ingest-live")]
    if len(filtered_stop) != len(stop):
        if filtered_stop:
            hooks["Stop"] = filtered_stop
        else:
            hooks.pop("Stop", None)
        removed.append("Stop")

    if not removed:
        console.print("[yellow]Longhand hooks were not installed.[/yellow]")
        return

    _backup(CLAUDE_SETTINGS_PATH)
    _save_json(CLAUDE_SETTINGS_PATH, settings)
    console.print(f"[green]✓[/green] Removed hook(s): {', '.join(removed)}")


# ─── Reconciler launchd install ───────────────────────────────────────────

RECONCILER_PLIST_LABEL = "com.longhand.reconcile"
RECONCILER_PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{RECONCILER_PLIST_LABEL}.plist"
RECONCILER_INTERVAL_SECONDS = 30 * 60  # 30 minutes


def _reconciler_plist_xml(longhand_bin: str, log_path: Path) -> str:
    # launchd does not inherit shell env: bake the resolved data dir in, or a
    # LONGHAND_DATA_DIR-relocated store would be invisible to the reconciler.
    from longhand.storage.store import resolve_data_dir

    data_dir = resolve_data_dir()
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{RECONCILER_PLIST_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{longhand_bin}</string>
        <string>reconcile</string>
        <string>--fix</string>
    </array>
    <key>StartInterval</key>
    <integer>{RECONCILER_INTERVAL_SECONDS}</integer>
    <key>RunAtLoad</key>
    <false/>
    <key>StandardOutPath</key>
    <string>{log_path}</string>
    <key>StandardErrorPath</key>
    <string>{log_path}</string>
    <key>ProcessType</key>
    <string>Background</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>LONGHAND_DATA_DIR</key>
        <string>{data_dir}</string>
    </dict>
</dict>
</plist>
"""


def schedule_install_reconciler() -> None:
    """Install a launchd job that runs ``longhand reconcile --fix`` every 30 minutes.

    Belt-and-suspenders for the silent-crash failure mode: if Claude Code
    crashes hard enough that neither the Stop hook nor SessionEnd fired,
    the next reconciler tick will catch up the missing transcripts.

    macOS-only for now (uses launchd). Idempotent: re-running overwrites
    the plist with the current longhand binary path.
    """
    if sys.platform != "darwin":
        console.print(
            "[yellow]Reconciler installer is macOS-only. "
            "On Linux, set up a cron/systemd-user job for `longhand reconcile --fix`.[/yellow]"
        )
        return

    longhand_bin = shutil.which("longhand")
    if not longhand_bin:
        console.print(
            "[red]✗[/red] `longhand` not on PATH — install it first "
            "([bold]pip install longhand[/bold])."
        )
        raise typer.Exit(1)

    from longhand.storage.store import resolve_data_dir as _resolve

    logs_dir = _resolve() / "logs"
    make_private_dir(logs_dir)
    log_path = logs_dir / "reconcile.log"

    RECONCILER_PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    RECONCILER_PLIST_PATH.write_text(_reconciler_plist_xml(longhand_bin, log_path))

    # Reload via launchctl so it picks up the new/updated plist immediately.
    import subprocess as _sp

    try:
        _sp.run(
            ["launchctl", "unload", str(RECONCILER_PLIST_PATH)],
            check=False,
            capture_output=True,
        )
        load = _sp.run(
            ["launchctl", "load", str(RECONCILER_PLIST_PATH)],
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        load = None

    body = [
        f"[green]✓[/green] Installed reconciler at [bold]{RECONCILER_PLIST_PATH}[/bold]",
        f"[dim]Runs:[/dim] {longhand_bin} reconcile --fix",
        f"[dim]Interval:[/dim] every {RECONCILER_INTERVAL_SECONDS // 60} minutes",
        f"[dim]Log:[/dim] {log_path}",
    ]
    if load is not None and load.returncode != 0 and load.stderr:
        body.append(f"[yellow]⚠[/yellow] launchctl load: {load.stderr.strip()}")

    console.print(Panel.fit("\n".join(body), title="Reconciler installed", border_style="green"))


def schedule_uninstall_reconciler() -> None:
    """Remove the launchd reconciler job."""
    if not RECONCILER_PLIST_PATH.exists():
        console.print("[yellow]Reconciler was not installed.[/yellow]")
        return

    import subprocess as _sp

    try:
        _sp.run(
            ["launchctl", "unload", str(RECONCILER_PLIST_PATH)],
            check=False,
            capture_output=True,
        )
    except FileNotFoundError:
        pass

    try:
        RECONCILER_PLIST_PATH.unlink()
    except OSError as e:
        console.print(f"[red]✗[/red] Could not remove plist: {e}")
        raise typer.Exit(1) from e

    console.print("[green]✓[/green] Removed reconciler launchd job")


# ─── MCP install ───────────────────────────────────────────────────────────


def mcp_install() -> bool:
    """Install Longhand's MCP server into Claude Desktop config.

    False when Claude Desktop is not on this machine. macOS is exempt: the
    config has always been written there ahead of the app.
    """
    if sys.platform != "darwin" and not CLAUDE_DESKTOP_CONFIG_PATH.parent.is_dir():
        console.print(
            f"[yellow]Claude Desktop not found (no {escape(str(CLAUDE_DESKTOP_CONFIG_PATH.parent))}); "
            "nothing was written. If it is installed, open it once and run "
            "longhand mcp install again.[/yellow]\n"
            f"[dim]For Claude Code, run: {CLAUDE_CODE_MCP_ADD}[/dim]",
            soft_wrap=True,
        )
        return False

    config = _load_json(CLAUDE_DESKTOP_CONFIG_PATH)
    backup = _backup(CLAUDE_DESKTOP_CONFIG_PATH)

    longhand_bin = shutil.which("longhand") or sys.executable
    args = ["-m", "longhand.mcp_server"] if longhand_bin == sys.executable else ["mcp-server"]

    mcp_servers = config.setdefault("mcpServers", {})
    mcp_servers["longhand"] = {
        "command": longhand_bin,
        "args": args,
    }

    _save_json(CLAUDE_DESKTOP_CONFIG_PATH, config)

    console.print(
        Panel.fit(
            f"[green]✓[/green] Installed Longhand MCP server\n"
            f"[dim]Config:[/dim] {CLAUDE_DESKTOP_CONFIG_PATH}\n"
            f"[dim]Backup:[/dim] {backup or 'n/a'}\n\n"
            f"Restart Claude Desktop to activate. After restart, Claude will have "
            f"access to [bold]recall[/bold], [bold]recall_project_status[/bold], "
            f"[bold]find_episodes[/bold], and more.",
            title="MCP installed",
            border_style="green",
        )
    )
    return True


def mcp_uninstall() -> None:
    """Remove Longhand's MCP server from Claude Desktop config."""
    if not CLAUDE_DESKTOP_CONFIG_PATH.exists():
        console.print("[yellow]No Claude Desktop config found.[/yellow]")
        return

    config = _load_json(CLAUDE_DESKTOP_CONFIG_PATH)
    servers = config.get("mcpServers", {})
    if "longhand" not in servers:
        console.print("[yellow]Longhand MCP server was not installed.[/yellow]")
        return

    _backup(CLAUDE_DESKTOP_CONFIG_PATH)
    servers.pop("longhand", None)
    _save_json(CLAUDE_DESKTOP_CONFIG_PATH, config)
    console.print("[green]✓[/green] Removed Longhand MCP server")


# ─── Ingest single session (for hook) ──────────────────────────────────────


def _hook_data_dir(data_dir: str | None) -> Path:
    """LonghandStore's data-dir choice without constructing a store —
    store-open failures still need somewhere to leave a breadcrumb."""
    from longhand.storage.store import resolve_data_dir

    return resolve_data_dir(data_dir)


def _log_hook_error(data_dir: Path, message: str) -> None:
    """Append one line to the daily hook-error log. Never raises — the log is
    best-effort breadcrumbs for doctor, not another way for a hook to fail."""
    try:
        logs = data_dir / "logs"
        make_private_dir(logs)
        now = datetime.now(timezone.utc)
        line = f"{now.isoformat(timespec='seconds')} {message}\n"
        with (logs / f"hook-errors-{now.strftime('%Y-%m-%d')}.log").open("a") as fh:
            fh.write(line)
    except Exception:
        pass


def retry_log_line(command: str, name: str, outcome: str, waited_s: float) -> str:
    """One line for a background retry's log (logs/<kind>-<date>.log).

    Each retry stands for one Stop or SessionEnd hook that found the ingest
    lock busy, so these logs count lock-outs and show what retries recovered.
    """
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return f"{stamp} {command} retry: {name} {outcome} after waiting {waited_s:.1f}s"


def ingest_single_session(
    transcript: str,
    data_dir: str | None = None,
    run_analysis: bool = True,
    hook_mode: bool = False,
    wait_lock_s: float = 0.0,
) -> None:
    """Ingest a single Claude Code JSONL file.

    Called by the SessionEnd hook (``hook_mode=True``, transcript from stdin)
    and by humans passing an explicit ``--transcript`` (``hook_mode=False``).
    Non-blocking, fast (~1-2s) when analysis runs; even faster when skipped.
    Pass ``run_analysis=False`` to skip the analysis pass (no episodes,
    segments, or session/project vectors); events are still stored and
    embedded. Power users can run the analysis later via
    ``longhand analyze --all``.

    Hook mode never exits nonzero: a failing hook must not crash the Claude
    Code hook chain, so every failure becomes a one-line stderr note plus a
    breadcrumb in ``logs/hook-errors-YYYY-MM-DD.log`` (surfaced by ``longhand
    doctor``), and the transcript is left for reconcile to heal. Explicit CLI
    use keeps loud exit-1 failures — human misuse deserves an error.

    Takes the ingest lock: parallel sessions ending together would otherwise
    open concurrent ChromaDB writers on the same directory, which ChromaDB
    does not tolerate. The hook never waits for it: a locked-out hook hands
    the ingest to a detached retry (``spawn_ingest_retry``), which runs this
    with ``wait_lock_s > 0`` and ingests as soon as the lock frees. A retry
    that times out leaves a ``lock-timeout`` breadcrumb, and reconcile heals
    the transcript once it has been quiet for 30 minutes. A locked-out
    explicit run just reports the busy lock.
    """
    from longhand.recall.project_fallback import (
        claim_ingest_lock,
        claim_ingest_lock_with_wait,
        release_ingest_lock,
        release_ingest_retry,
        spawn_ingest_retry,
    )

    def _hook_fail(bucket: str, detail: str) -> None:
        """One stderr line + one log breadcrumb; the caller returns exit-0."""
        line = f"ingest-session {bucket}: {detail}"
        print(f"longhand: {line}", file=sys.stderr)
        _log_hook_error(_hook_data_dir(data_dir), line)

    path = Path(transcript).expanduser()
    if not path.exists():
        if hook_mode:
            _hook_fail("missing-transcript", str(path))
            return
        console.print(f"[red]Transcript not found: {transcript}[/red]")
        raise typer.Exit(1)

    try:
        store = LonghandStore(data_dir=data_dir)
    except Exception as e:
        if hook_mode:
            _hook_fail("store-open-failed", f"{type(e).__name__}: {e}")
            return
        console.print(f"[red]✗[/red] Could not open the Longhand store: {e}")
        raise typer.Exit(1) from e

    if wait_lock_s > 0:
        started = time.monotonic()
        claimed = claim_ingest_lock_with_wait(store, timeout_s=wait_lock_s)
        waited_s = time.monotonic() - started
        release_ingest_retry(store.data_dir, "ingest-session", path)
        if not claimed:
            _hook_fail("lock-timeout", str(path))
            return
        print(retry_log_line("ingest-session", path.name, "lock free", waited_s), flush=True)
    elif not claim_ingest_lock(store):
        retry = spawn_ingest_retry(store.data_dir, "ingest-session", path) if hook_mode else None
        if retry == "spawned":
            then = "retrying in the background once it finishes"
        elif retry == "waiting":
            then = "a background retry is already waiting for it"
        elif retry == "failed":
            _hook_fail("retry-spawn-failed", str(path))
            then = "`longhand reconcile --fix` will pick it up"
        else:
            then = "run it again once the other ingest finishes"
        console.print(
            f"[yellow]Another Longhand ingest is running — deferring {path.name}; {then}.[/yellow]"
        )
        return

    try:
        try:
            # The parser constructor enforces the oversize cap (ValueError).
            # Distinct bucket: reconcile books these under skipped_oversize,
            # and the breadcrumb should say why the session never appears.
            parser = JSONLParser(path)
        except ValueError as e:
            if hook_mode:
                _hook_fail("oversize-transcript", str(e))
                return
            console.print(f"[red]✗[/red] {e}")
            raise typer.Exit(1) from e
        events = list(parser.parse_events())
        if not events:
            console.print(f"[yellow]No events in {path.name}[/yellow]")
            return
        session = parser.build_session(events)
        result = store.ingest_session(
            session, events, run_analysis=run_analysis, transcript_size=parser.parsed_size
        )
        console.print(
            f"[green]✓[/green] Ingested {session.session_id[:8]} — "
            f"{result['events_stored']} events, "
            f"{result['episodes']} episodes"
        )
    except typer.Exit:
        raise
    except Exception as e:
        if hook_mode:
            _hook_fail("ingest-failed", f"{path.name}: {type(e).__name__}: {e}")
            return
        console.print(f"[red]✗[/red] Failed to ingest {path.name}: {e}")
        raise typer.Exit(1) from e
    finally:
        release_ingest_lock(store)


# ─── Live ingest (for Stop hook) ──────────────────────────────────────────


def _live_best_project_cwd(store: LonghandStore, session_id: str) -> str | None:
    """Most-common event cwd for a session that resolves to a real project root
    ($HOME and marker-less dirs excluded) — the same signal `build_session` uses.

    SQL-driven and bounded so it stays cheap in the per-turn Stop hook, and never
    raises. Returns None when no project cwd is found, in which case the caller
    preserves the existing cwd rather than overwriting it. Replaces the old
    `MAX(cwd)` pick, which chose a meaningless lexicographic max and drifted cwd
    out of sync with project_id.
    """
    from longhand.analysis.project_inference import find_project_root_strict
    from longhand.parser import _resolve_cwd_to_project

    try:
        with store.sqlite.connect() as conn:
            rows = conn.execute(
                "SELECT cwd, COUNT(*) AS n FROM events "
                "WHERE session_id = ? AND cwd IS NOT NULL AND cwd != '' "
                "GROUP BY cwd ORDER BY n DESC",
                (session_id,),
            ).fetchall()
    except Exception:
        return None

    try:
        home_resolved = Path.home().resolve()
    except (OSError, PermissionError):
        home_resolved = None

    counts: dict[str, int] = {}
    for row in rows[:20]:  # bounded, mirrors _MAX_UNIQUE_CWDS_SCANNED
        root = _resolve_cwd_to_project(row["cwd"], home_resolved, find_project_root_strict)
        if root:
            counts[root] = counts.get(root, 0) + int(row["n"])
    if not counts:
        return None
    return max(counts, key=lambda k: counts[k])


def ingest_live_tail(
    transcript: str,
    data_dir: str | None = None,
    *,
    wait_lock_s: float = 0.0,
    retry_on_lock: bool = False,
) -> dict:
    """Tail-read new bytes of a Claude Code transcript and upsert their events.

    Called by the Stop hook (fires once per assistant turn). Idempotent and
    fast — skips heavy analysis (episodes, segments, embeddings, project
    inference). The full pass still runs at SessionEnd; this just keeps the
    events table fresh during the session so a crash doesn't lose work.

    The lock claim never blocks the hook. When another ingest holds it,
    ``retry_on_lock=True`` (the Stop hook) hands the turn to a detached
    retry (``spawn_ingest_retry``), so the tail is read once the lock frees
    even if no later Stop comes. That retry runs this with
    ``wait_lock_s > 0``: it waits for the lock, never spawns, and on a
    timeout leaves a ``lock-timeout`` breadcrumb. Direct calls do neither.

    Returns a small dict with counts. Never raises — designed to be called
    from a hook chain that must not crash Claude Code.
    """
    from longhand.recall.project_fallback import (
        claim_ingest_lock,
        claim_ingest_lock_with_wait,
        release_ingest_lock,
        release_ingest_retry,
        spawn_ingest_retry,
    )

    summary: dict = {
        "events": 0,
        "session_id": None,
        "skipped": None,
        "advanced_to": None,
        "retry": None,  # the hook's lock-out: "spawned", "waiting" or "failed"
        "waited_s": None,  # a retry: seconds spent waiting for the lock
    }

    path = Path(transcript).expanduser()
    if not path.exists():
        summary["skipped"] = "transcript-missing"
        return summary

    try:
        current_size = path.stat().st_size
    except OSError:
        summary["skipped"] = "stat-failed"
        return summary

    if current_size == 0:
        summary["skipped"] = "empty"
        return summary

    locked = False
    try:
        # LonghandStore() runs migrations and opens ChromaDB — it can raise
        # (corrupted store, disk full, migration race), so it must sit inside
        # this guard: nothing in this function may raise into the Stop hook.
        store = LonghandStore(data_dir=data_dir)

        if store.sqlite.live_caught_up(str(path), current_size):
            summary["skipped"] = "caught-up"
            return summary

        if wait_lock_s > 0:
            started = time.monotonic()
            locked = claim_ingest_lock_with_wait(store, timeout_s=wait_lock_s)
            summary["waited_s"] = round(time.monotonic() - started, 1)
            # Before reading: a turn locked out from here on spawns its own
            # retry instead of counting on this one.
            release_ingest_retry(store.data_dir, "ingest-live", path)
            if not locked:
                summary["skipped"] = "lock-timeout"
                _log_hook_error(store.data_dir, f"ingest-live lock-timeout: {path}")
                return summary
            if store.sqlite.live_caught_up(str(path), path.stat().st_size):
                summary["skipped"] = "caught-up"  # the lock's holder read it
                return summary
        elif claim_ingest_lock(store):
            locked = True
        else:
            # Never block the hook. The next Stop may never come (the session
            # can end on this turn), so a detached retry waits instead.
            summary["skipped"] = "locked"
            if retry_on_lock:
                summary["retry"] = spawn_ingest_retry(store.data_dir, "ingest-live", path)
                if summary["retry"] == "failed":
                    # Rare (a lock-out and a failed spawn), so worth the I/O:
                    # nothing is coming for this turn but reconcile.
                    _log_hook_error(store.data_dir, f"ingest-live retry-spawn-failed: {path}")
            return summary

        start_offset = store.sqlite.get_live_offset(str(path))

        try:
            parser = JSONLParser(path)
        except (ValueError, FileNotFoundError):
            summary["skipped"] = "parser-init-failed"
            return summary

        new_events, safe_offset = parser.parse_tail_from_offset(start_offset, base_sequence=0)

        if safe_offset <= start_offset:
            # No complete line yet — leave offset unchanged.
            summary["skipped"] = "no-complete-line"
            return summary

        if not new_events:
            # Complete lines but they didn't parse into events (e.g. queue
            # operations, file-history snapshots that yielded nothing). Still
            # advance the offset so we don't re-read them.
            with store.sqlite.connect() as conn:
                row = conn.execute(
                    "SELECT session_id FROM ingestion_log WHERE transcript_path = ?",
                    (str(path),),
                ).fetchone()
            existing = row["session_id"] if row else None
            if existing:
                store.sqlite.update_live_progress(
                    transcript_path=str(path),
                    session_id=existing,
                    last_offset=safe_offset,
                    event_count=0,
                )
                summary["session_id"] = existing
                summary["advanced_to"] = safe_offset
            else:
                summary["skipped"] = "no-session-id"
            return summary

        session_id = next((e.session_id for e in new_events if e.session_id), None)
        if not session_id:
            with store.sqlite.connect() as conn:
                row = conn.execute(
                    "SELECT session_id FROM ingestion_log WHERE transcript_path = ?",
                    (str(path),),
                ).fetchone()
            session_id = row["session_id"] if row else None
        if not session_id:
            summary["skipped"] = "no-session-id"
            return summary

        # Re-derive sequence numbers so the new tail slots after existing rows.
        with store.sqlite.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(sequence), -1) AS s FROM events WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            base_seq = int(row["s"]) + 1 if row else 0

        for idx, event in enumerate(new_events):
            event.sequence = base_seq + idx
            if not event.session_id:
                event.session_id = session_id

        store.sqlite.insert_events(new_events)
        pairs = store.sqlite.build_tool_pairs_from_events(new_events)
        if pairs:
            store.sqlite.upsert_tool_pairs(pairs)

        # Aggregate session stats from the events table so the in-progress
        # session row is queryable via list_sessions / search.
        with store.sqlite.connect() as conn:
            agg = conn.execute(
                """
                SELECT
                    COUNT(*) AS event_count,
                    MIN(timestamp) AS started_at,
                    MAX(timestamp) AS ended_at,
                    SUM(CASE WHEN event_type = 'user_message' THEN 1 ELSE 0 END) AS user_count,
                    SUM(CASE WHEN event_type LIKE 'assistant_%' THEN 1 ELSE 0 END) AS asst_count,
                    SUM(CASE WHEN event_type = 'tool_call' THEN 1 ELSE 0 END) AS tool_count,
                    SUM(
                        CASE WHEN event_type = 'tool_call'
                             AND file_operation IN ('edit','write','multi_edit','notebook_edit')
                        THEN 1 ELSE 0 END
                    ) AS edit_count,
                    MAX(git_branch) AS git_branch,
                    MAX(model) AS model
                FROM events
                WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()

            existing_session = conn.execute(
                "SELECT started_at, project_path FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()

        started_at = (agg["started_at"] if agg and agg["started_at"] else None) or (
            existing_session["started_at"] if existing_session else utcnow().isoformat()
        )
        ended_at = agg["ended_at"] if agg and agg["ended_at"] else utcnow().isoformat()

        # Derive cwd the same way build_session does (mode of project-resolving
        # cwds), not MAX(cwd). None → the UPSERT's COALESCE preserves the existing
        # cwd, so an in-progress session never drifts out of sync with its project.
        best_cwd = _live_best_project_cwd(store, session_id)

        with store.sqlite.connect() as conn:
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, project_path, transcript_path, started_at, ended_at,
                    event_count, user_message_count, assistant_message_count,
                    tool_call_count, file_edit_count, git_branch, cwd, model, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    transcript_path = excluded.transcript_path,
                    ended_at = excluded.ended_at,
                    event_count = excluded.event_count,
                    user_message_count = excluded.user_message_count,
                    assistant_message_count = excluded.assistant_message_count,
                    tool_call_count = excluded.tool_call_count,
                    file_edit_count = excluded.file_edit_count,
                    cwd = COALESCE(excluded.cwd, sessions.cwd),
                    git_branch = COALESCE(excluded.git_branch, sessions.git_branch),
                    model = COALESCE(excluded.model, sessions.model),
                    ingested_at = excluded.ingested_at
                """,
                (
                    session_id,
                    existing_session["project_path"] if existing_session else best_cwd,
                    str(path),
                    started_at,
                    ended_at,
                    int(agg["event_count"]) if agg else len(new_events),
                    int(agg["user_count"] or 0) if agg else 0,
                    int(agg["asst_count"] or 0) if agg else 0,
                    int(agg["tool_count"] or 0) if agg else 0,
                    int(agg["edit_count"] or 0) if agg else 0,
                    agg["git_branch"] if agg else None,
                    best_cwd,
                    agg["model"] if agg else None,
                    utcnow().isoformat(),
                ),
            )

        store.sqlite.update_live_progress(
            transcript_path=str(path),
            session_id=session_id,
            last_offset=safe_offset,
            event_count=int(agg["event_count"]) if agg else len(new_events),
        )

        summary["events"] = len(new_events)
        summary["session_id"] = session_id
        summary["advanced_to"] = safe_offset
        return summary

    except Exception as e:
        summary["skipped"] = f"error:{type(e).__name__}"
        return summary
    finally:
        if locked:
            release_ingest_lock(store)
        if wait_lock_s > 0:
            release_ingest_retry(_hook_data_dir(data_dir), "ingest-live", path)


# ─── Doctor ────────────────────────────────────────────────────────────────


def _freshness_status(store: LonghandStore) -> str | None:
    """Check that recent on-disk JSONLs have corresponding sessions rows.

    Returns a Rich-formatted string, or None if the check couldn't be performed
    (e.g. ~/.claude/projects doesn't exist yet). For each JSONL whose mtime is
    within the last 7 days, check whether the sessions table has a row for it.
    Ratio drives the status: ≥0.9 green, ≥0.5 yellow, <0.5 red.

    A row alone doesn't prove the transcript is captured: a session whose last
    Stop hook found the ingest lock busy keeps its row but loses its tail.
    Transcripts that grew after their last full ingest and have gone quiet
    (reconcile's "changed" bucket) are counted too, and turn a green row
    yellow.
    """
    import time as _time

    from longhand.parser import MAX_FILE_SIZE_BYTES
    from longhand.recall.reconcile import full_ingest_state

    try:
        jsonls = discover_sessions()
    except Exception:
        return None
    if not jsonls:
        return None

    now = _time.time()
    cutoff = now - 7 * 86400
    recent: dict[str, os.stat_result] = {}
    for j in jsonls:
        try:
            st = j.stat()
        except (OSError, PermissionError):
            continue
        if st.st_mtime >= cutoff:
            recent[str(j)] = st

    if not recent:
        return "[green]✓[/green] no recent Claude Code activity"

    try:
        with store.sqlite.connect() as conn:
            placeholders = ",".join("?" * len(recent))
            rows = conn.execute(
                "SELECT DISTINCT transcript_path FROM sessions "
                f"WHERE transcript_path IN ({placeholders})",
                list(recent),
            ).fetchall()
        with_rows = [r[0] for r in rows]
        # A transcript over the parser's cap can't be re-ingested by any path
        # (reconcile books it under skipped_oversize): don't send the user to
        # a reconcile that cannot help.
        changed = sum(
            1
            for p in with_rows
            if recent[p].st_size <= MAX_FILE_SIZE_BYTES
            and full_ingest_state(store, p, recent[p], now) == "changed"
        )
    except Exception:
        return None

    ingested = len(with_rows)
    ratio = ingested / len(recent)
    summary = f"{ingested}/{len(recent)} transcripts ingested"
    if changed:
        summary += f", {changed} changed since their last full ingest"

    if ratio >= 0.9 and not changed:
        return f"[green]✓[/green] {summary}"
    if ratio >= 0.5:
        return (
            f"[yellow]⚠[/yellow] {summary} — run [bold]longhand reconcile --fix[/bold] to catch up"
        )
    return (
        f"[red]✗[/red] {summary} — hook may be silently failing. "
        "Run [bold]longhand reconcile --fix[/bold] and verify "
        "[bold]longhand hook install[/bold]."
    )


def _transcript_format_status(store: LonghandStore, days: int = 30) -> str:
    """Rich-formatted upstream-drift check: unknown transcript entry types.

    Claude Code adds entry types without notice; the parser preserves them as
    event_type='unknown' rows with raw_json intact. A pile of one NEW type
    means the transcript format drifted — a newer longhand probably reads it.
    Types already dispositioned (KNOWN_SKIP_ENTRY_TYPES or Codex
    CODEX_SKIP_RECORD_TYPES members stored before the skip existed, or
    deliberately-preserved TRIAGED_UNKNOWN_ENTRY_TYPES) are excluded —
    alarming on understood types forever would train users to ignore the row.
    The fixture corpora in tests/fixtures/transcript_shapes/ and
    tests/fixtures/codex_shapes/ regression-gate every known type; this row
    is how new drift surfaces on a live store.
    """
    from collections import Counter

    from longhand.codex import CODEX_SKIP_RECORD_TYPES
    from longhand.parser import KNOWN_SKIP_ENTRY_TYPES, TRIAGED_UNKNOWN_ENTRY_TYPES

    cutoff = (utcnow() - timedelta(days=days)).isoformat()
    try:
        with store.sqlite.connect() as conn:
            rows = conn.execute(
                "SELECT raw_json FROM events "
                "WHERE event_type = 'unknown' AND timestamp >= ? LIMIT 500",
                (cutoff,),
            ).fetchall()
    except Exception:
        return "[dim]—[/dim] could not inspect events"

    # Counter over the raw type in Python — JSON1 availability varies across
    # bundled SQLites, so no json_extract in the query.
    dispositioned = KNOWN_SKIP_ENTRY_TYPES | TRIAGED_UNKNOWN_ENTRY_TYPES | CODEX_SKIP_RECORD_TYPES
    counter: Counter[str] = Counter()
    for row in rows:
        try:
            raw = json.loads(row["raw_json"])
            entry_type = str(raw.get("type", "?"))
            # Codex rollouts nest the informative kind one level down
            # (response_item/<kind>, event_msg/<kind>) — name that, not
            # the envelope.
            if entry_type in ("response_item", "event_msg"):
                payload = raw.get("payload")
                kind = payload.get("type") if isinstance(payload, dict) else None
                entry_type = f"{entry_type}/{kind or '?'}"
        except Exception:
            entry_type = "?"
        if entry_type not in dispositioned:
            counter[entry_type] += 1

    if not counter:
        return f"[green]✓[/green] no undispositioned entry types in the last {days} days"

    top = ", ".join(f"{name} ×{n}" for name, n in counter.most_common(3))
    capped = "+" if len(rows) == 500 else ""
    return (
        f"[yellow]⚠[/yellow] {sum(counter.values())}{capped} unrecognized entries in the "
        f"last {days} days ({top}) — the transcript format has drifted; {_drift_remedy()}"
    )


def _drift_remedy() -> str:
    """Recommend upgrading only when a newer release actually exists.

    Telling someone already on the newest version to upgrade is a no-op, and
    a no-op remedy is the same Promise 5 defect the hook-error row had: the
    type genuinely isn't handled by any release yet, so the useful action is
    to report it. Cache-only — this row must never touch the network.
    """
    from longhand import update_check
    from longhand.version import __version__

    try:
        cached = update_check.read_cache()
        latest = cached.get("latest") if cached else None
        if latest and update_check.newer_available(__version__, latest):
            return f"[bold]pip install -U longhand[/bold] ({latest} is available)"
    except Exception:
        pass  # never let a diagnostic row raise
    return (
        "you are on the newest longhand, so these types aren't handled by any "
        "release yet — please report them at "
        "[bold]https://github.com/Wynelson94/longhand/issues[/bold]"
    )


# Hook-error classes that `reconcile` can actually heal. reconcile enumerates
# from DISK (discover_sessions), so it can only re-ingest a transcript that is
# still there: `ingest-failed` qualifies, and so do `lock-timeout` and
# `retry-spawn-failed` (a background retry that never got the lock, or never
# started, leaves its transcript behind its last full ingest, which reconcile
# re-ingests once the file is quiet). Nothing else does. A
# `missing-transcript` never landed and is invisible to the heal path forever;
# `oversize-transcript` would hit the same cap on re-ingest;
# `store-open-failed` blocks reconcile itself. Recommending reconcile for
# those is a no-op, which is a Promise 5 (honest metrics) violation — over
# the v0.13 bake, 21 of 23 real hook errors were the unhealable class.
_RECONCILE_HEALABLE = frozenset({"ingest-failed", "lock-timeout", "retry-spawn-failed"})


def _hook_error_class(line: str) -> str:
    """Extract the class token from a breadcrumb line, or "unknown".

    _log_hook_error writes ``<iso-ts> <command> <class>: <detail>`` — the
    class token is already there, so the split needs no new plumbing.
    """
    parts = line.split()
    if len(parts) < 3 or not parts[2].endswith(":"):
        return "unknown"
    return parts[2].removesuffix(":")


def _codex_finalize_status(store: LonghandStore) -> str | None:
    """Rich-formatted state of Codex rollouts captured exact-record-only.

    `archived` is a normal transient stage now: a thread is finalized (full
    pipeline) once it has been quiet for DEFAULT_FINALIZE_AFTER_SECONDS, by
    the codex-sync poller or the scheduled reconciler. So the row is green
    while every archived rollout is still being written, and yellow only when
    one has been quiet long enough and nothing has finalized it yet. None
    when nothing is archived.
    """
    import time

    from longhand.codex import DEFAULT_FINALIZE_AFTER_SECONDS

    try:
        with store.sqlite.connect() as conn:
            rows = conn.execute(
                "SELECT transcript_path FROM ingestion_log WHERE analysis_stage = 'archived'"
            ).fetchall()
    except Exception:
        return None
    settling = waiting = 0
    now = time.time()
    for row in rows:
        try:
            idle = now - Path(row[0]).stat().st_mtime
        except OSError:
            continue  # rollout gone from disk: nothing can finalize it
        if idle < DEFAULT_FINALIZE_AFTER_SECONDS:
            settling += 1
        else:
            waiting += 1
    minutes = DEFAULT_FINALIZE_AFTER_SECONDS // 60
    if waiting:
        return (
            f"[yellow]⚠[/yellow] {waiting} awaiting the finalizer — "
            f"[bold]longhand codex-sync[/bold] and [bold]reconcile --fix[/bold] run it on "
            "their schedules; run codex-sync now to index immediately"
        )
    if settling:
        return (
            f"[green]✓[/green] {settling} Codex thread(s) active — "
            f"indexed {minutes} min after they go quiet"
        )
    return None


def _archived_session_count(store: LonghandStore) -> int:
    """Sessions captured exact-record-only (Codex `archived` stage): no vectors yet."""
    try:
        with store.sqlite.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM ingestion_log WHERE analysis_stage = 'archived'"
            ).fetchone()
        return int(row[0]) if row else 0
    except Exception:
        return 0


def _age_text(iso_timestamp: str) -> str:
    """'3 min ago' style age for a stored ISO timestamp; '' if unparseable."""
    try:
        then = datetime.fromisoformat(iso_timestamp)
        if then.tzinfo is None:
            then = then.replace(tzinfo=timezone.utc)
        seconds = max(0, int((utcnow() - then).total_seconds()))
    except Exception:
        return ""
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    return f"{seconds // 86400} d ago"


def _codex_capture_status(store: LonghandStore) -> str | None:
    """Codex rollouts on disk vs. captured in the archive.

    None when there is no Codex home: a machine without Codex should not see
    a Codex row at all. Subagent threads are reported separately because
    capture skips them by default.
    """
    from longhand.codex import discover_codex_sessions, is_subagent_rollout, read_session_meta

    try:
        files = discover_codex_sessions()
    except Exception:
        return None
    if not files:
        return None
    primary = [f for f in files if not is_subagent_rollout(read_session_meta(f))]
    try:
        with store.sqlite.connect() as conn:
            rows = conn.execute(
                "SELECT transcript_path, file_size, ingested_at FROM ingestion_log "
                "WHERE session_id LIKE 'codex:%'"
            ).fetchall()
    except Exception:
        return "[dim]—[/dim] could not inspect the archive"
    captured = {r["transcript_path"]: r for r in rows}
    current = 0
    for f in primary:
        row = captured.get(str(f))
        try:
            if row is not None and row["file_size"] == f.stat().st_size:
                current += 1
        except OSError:
            pass
    behind = len(primary) - current
    latest = max((r["ingested_at"] for r in rows if r["ingested_at"]), default=None)
    age = f", last capture {_age_text(latest)}" if latest and _age_text(latest) else ""
    subagents = len(files) - len(primary)
    note = f" [dim]({subagents} subagent thread(s) skipped by default)[/dim]" if subagents else ""
    if behind == 0:
        return f"[green]✓[/green] {current}/{len(primary)} rollouts captured{age}{note}"
    return (
        f"[yellow]⚠[/yellow] {behind} of {len(primary)} rollouts new or changed since "
        f"capture{age} — run [bold]longhand codex-sync[/bold] "
        f"([bold]reconcile --fix[/bold] also captures them on its schedule){note}"
    )


def _hook_errors_status(store: LonghandStore, days: int = 7) -> str:
    """Rich-formatted count of hook-error breadcrumbs in the last `days` days.

    Complements _freshness_status: freshness says "something is missing";
    this row says why — every hook-mode ingest failure leaves one line in
    logs/hook-errors-YYYY-MM-DD.log (see _log_hook_error).

    The remedy is split by class: only classes reconcile can genuinely heal
    get the reconcile advice. Anything else says plainly that there is
    nothing to heal, rather than recommending a command that cannot help.
    """
    from collections import Counter

    logs = store.data_dir / "logs"
    window_start = datetime.now(timezone.utc).date() - timedelta(days=days - 1)
    counts: Counter[str] = Counter()
    for f in logs.glob("hook-errors-*.log"):
        try:
            day = date.fromisoformat(f.stem.removeprefix("hook-errors-"))
        except ValueError:
            continue  # unrecognized filename — not ours to count
        if day < window_start:
            continue
        try:
            with f.open() as fh:
                counts.update(_hook_error_class(line) for line in fh if line.strip())
        except OSError:
            continue
    count = sum(counts.values())
    if count == 0:
        return f"[green]✓[/green] none in the last {days} days"

    healable_classes = sorted(cls for cls in counts if cls in _RECONCILE_HEALABLE)
    healable = sum(counts[cls] for cls in healable_classes)
    # Largest class first so the dominant failure mode leads the remedy.
    breakdown = ", ".join(
        f"{n} {cls}" for cls, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    )
    if healable == count:
        remedy = "[bold]longhand reconcile --fix[/bold] heals missed ingests"
    elif healable:
        remedy = (
            f"[bold]longhand reconcile --fix[/bold] heals the {healable} "
            f"{' and '.join(healable_classes)}; "
            "the rest were never written — nothing to heal"
        )
    else:
        remedy = "these were never written — nothing to heal"
    return (
        f"[yellow]⚠[/yellow] {count} in the last {days} days ({breakdown}) — see "
        f"[bold]{logs}/hook-errors-*.log[/bold]; {remedy}"
    )


def _human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TB"


def _claude_code_mcp_source(home: Path) -> str | None:
    """How Claude Code gets the longhand server, or None when nothing provides it."""

    def _dict(value: object) -> dict:
        return value if isinstance(value, dict) else {}

    def _read(path: Path) -> dict:
        try:
            return _dict(_load_json(path))
        except (OSError, ValueError):
            return {}

    user = _read(home / ".claude.json")
    if "longhand" in _dict(user.get("mcpServers")):
        return "installed"

    # Installed plugins are keyed "<plugin>@<marketplace>"; settings.json can switch one off.
    plugins = _dict(_read(home / ".claude" / "plugins" / "installed_plugins.json").get("plugins"))
    switches = _dict(_read(home / ".claude" / "settings.json").get("enabledPlugins"))
    for key in plugins:
        if key.split("@")[0] == "longhand" and switches.get(key) is not False:
            return "provided by the Longhand plugin"

    here = Path.cwd()
    if "longhand" in _dict(_read(here / ".mcp.json").get("mcpServers")):
        return "in this project's .mcp.json (this project only)"
    projects = _dict(user.get("projects"))
    scoped = [p for p, cfg in projects.items() if "longhand" in _dict(_dict(cfg).get("mcpServers"))]
    if scoped:
        return f"installed for {len(scoped)} project(s) only, not for every project"
    return None


def doctor(json_out: bool = False) -> None:
    """Diagnose Longhand installation and data."""
    rows: list[tuple[str, str]] = []

    def _row(label: str, value: str) -> None:
        rows.append((label, value))

    # 1. longhand on PATH?
    longhand_bin = shutil.which("longhand")
    if longhand_bin:
        _row("longhand CLI", f"[green]✓[/green] {longhand_bin}")
    else:
        _row(
            "longhand CLI",
            "[yellow]⚠[/yellow] not on PATH (run [bold]pip install longhand[/bold])",
        )

    # 1b. Version freshness — the ONLY doctor check that goes online (a single
    # HTTPS GET to pypi.org; opt-out via LONGHAND_NO_UPDATE_CHECK=1).
    from longhand import update_check

    _row("Version", update_check.doctor_status())

    # 2. SessionEnd + Stop + UserPromptSubmit hooks installed?
    hook_installed = False
    hook_stale = False
    stop_hook_installed = False
    prompt_hook_installed = False
    if CLAUDE_SETTINGS_PATH.exists():
        settings = _load_json(CLAUDE_SETTINGS_PATH)
        for h in settings.get("hooks", {}).get("SessionEnd", []):
            if _entry_contains_command(h, "longhand ingest-session"):
                hook_installed = True
                if _hook_command_is_stale(h):
                    hook_stale = True
                break
        for h in settings.get("hooks", {}).get("Stop", []):
            if _entry_contains_command(h, "longhand ingest-live"):
                stop_hook_installed = True
                break
        for h in settings.get("hooks", {}).get("UserPromptSubmit", []):
            if _entry_contains_command(h, "__prompt-hook-run"):
                prompt_hook_installed = True
                break

    if hook_stale:
        _row(
            "SessionEnd hook",
            "[red]✗[/red] stale — uses pre-0.5.2 $CLAUDE_TRANSCRIPT_PATH "
            "(silently failing). Run [bold]longhand hook install[/bold] to upgrade.",
        )
    elif hook_installed:
        _row("SessionEnd hook", "[green]✓[/green] installed (final/full ingest)")
    else:
        _row(
            "SessionEnd hook",
            "[yellow]⚠[/yellow] not installed (run [bold]longhand hook install[/bold])",
        )

    if stop_hook_installed:
        _row("Stop hook", "[green]✓[/green] installed (live tail per turn)")
    else:
        _row(
            "Stop hook",
            "[yellow]⚠[/yellow] not installed — in-progress sessions invisible. "
            "Run [bold]longhand hook install[/bold].",
        )

    if prompt_hook_installed:
        _row("UserPromptSubmit hook", "[green]✓[/green] installed (auto-context)")
    else:
        _row(
            "UserPromptSubmit hook",
            "[yellow]⚠[/yellow] not installed (run [bold]longhand prompt-hook install[/bold])",
        )

    # 2b. Reconciler launchd job (macOS only)
    if sys.platform == "darwin":
        if RECONCILER_PLIST_PATH.exists():
            _row(
                "Reconciler job",
                "[green]✓[/green] installed (launchd, every 30 min)",
            )
        else:
            _row(
                "Reconciler job",
                "[dim]—[/dim] not installed "
                "(run [bold]longhand schedule install-reconciler[/bold])",
            )

    # 3. Claude Desktop MCP installed?
    mcp_installed = False
    if CLAUDE_DESKTOP_CONFIG_PATH.exists():
        config = _load_json(CLAUDE_DESKTOP_CONFIG_PATH)
        if "longhand" in config.get("mcpServers", {}):
            mcp_installed = True

    if mcp_installed:
        _row("Claude Desktop MCP", "[green]✓[/green] installed")
    else:
        _row(
            "Claude Desktop MCP",
            "[dim]—[/dim] not installed (run [bold]longhand mcp install[/bold])",
        )

    # 4. Claude Code MCP installed?
    cc_mcp_source = _claude_code_mcp_source(Path.home())
    if cc_mcp_source:
        _row("Claude Code MCP", f"[green]✓[/green] {cc_mcp_source}")
    else:
        _row(
            "Claude Code MCP",
            f"[dim]—[/dim] not installed (run [bold]{CLAUDE_CODE_MCP_ADD}[/bold])",
        )

    # 4. Data directory
    store = LonghandStore()
    data_ok = store.data_dir.exists() and store.data_dir.is_dir()
    from longhand.storage.store import data_dir_source

    _row(
        "Data directory",
        (f"[green]✓[/green] {store.data_dir}" if data_ok else f"[red]✗[/red] {store.data_dir}")
        + f" [dim](source: {data_dir_source()})[/dim]",
    )

    # 5. Recent ingest freshness — detects silently broken hooks. If Claude
    # Code wrote N transcripts in the last 7 days but only M got ingested,
    # the hook is either misconfigured or failing quietly.
    freshness_row = _freshness_status(store)
    if freshness_row:
        _row("Recent ingest (7d)", freshness_row)

    # 5b. Hook failures breadcrumbed by ingest-session's hook mode — freshness
    # says "something is missing"; this row says why.
    _row("Hook errors (7d)", _hook_errors_status(store))

    # 5c. Upstream-drift canary: unknown transcript entry types accumulating
    # means Claude Code's format moved and this longhand can't read the new
    # entries yet.
    _row("Transcript format", _transcript_format_status(store))

    # 5d. Codex capture — only on a machine that has Codex rollouts.
    codex_row = _codex_capture_status(store)
    if codex_row:
        _row("Codex capture", codex_row)

    # 6. Stats
    stats = store.stats()
    _row("Sessions ingested", f"{stats.get('sessions', 0):,}")
    _row("Events stored", f"{stats.get('events', 0):,}")
    _row("Projects inferred", f"{stats.get('projects', 0):,}")
    _row("Episodes extracted", f"{stats.get('episodes', 0):,}")

    # Archived Codex sessions have no outcome row either, but `analyze` is
    # the wrong remedy for them: it rebuilds outcomes and episodes without
    # ever embedding the events, so search would stay blind. They get their
    # own row, whose remedy is the finalizer (Promise 5).
    archived = _archived_session_count(store)
    sessions_needing_analysis = max(
        0, stats.get("sessions", 0) - stats.get("outcomes", 0) - archived
    )
    if sessions_needing_analysis > 0:
        _row(
            "Sessions needing analysis",
            f"[yellow]{sessions_needing_analysis}[/yellow] (run [bold]longhand analyze --all[/bold])",
        )
    finalize_row = _codex_finalize_status(store)
    if finalize_row:
        _row("Codex finalizer", finalize_row)

    # 7. Storage footprint — the corpus grows forever by design, but nothing
    # surfaced how big it had gotten (3 GB observed in the wild).
    db_file = store.data_dir / "longhand.db"
    db_size = db_file.stat().st_size if db_file.exists() else 0
    chroma_dir = store.data_dir / "chroma"
    chroma_size = (
        sum(f.stat().st_size for f in chroma_dir.rglob("*") if f.is_file())
        if chroma_dir.exists()
        else 0
    )
    _row("Storage", f"SQLite {_human_size(db_size)} · vectors {_human_size(chroma_size)}")

    # 8. Opt-in git backup: off unless `longhand backup init` ran on this machine.
    from longhand.backup.service import backup_status_line

    _row("Backup", escape(backup_status_line(store.data_dir)))

    with store.sqlite.connect() as conn:
        aux_events = conn.execute(
            "SELECT COUNT(*) FROM events WHERE event_type = 'unknown'"
        ).fetchone()[0]
    if aux_events > 0:
        _row(
            "Aux/unknown events",
            f"[yellow]{aux_events:,}[/yellow] stored orchestration noise "
            "(reclaim: [bold]longhand db vacuum --prune-aux[/bold])",
        )

    if json_out:
        from rich.text import Text as _Text

        print(
            json.dumps({label: _Text.from_markup(value).plain for label, value in rows}, indent=2)
        )
        return

    table = Table(title="Longhand Doctor", show_header=False, border_style="cyan")
    table.add_column("Check", style="bold")
    table.add_column("Status")
    for label, value in rows:
        table.add_row(label, value)
    console.print(table)
