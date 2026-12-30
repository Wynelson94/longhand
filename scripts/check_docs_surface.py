#!/usr/bin/env python3
"""Check docs against the tools, commands and test count Longhand really has.

    python scripts/check_docs_surface.py [FILE_OR_DIR ...]

With no arguments it checks this repo's own docs, as CI does through
tests/test_surface_consistency.py. The wiki is a separate repo that CI cannot
see, so point this at a clone of it before pushing there.
"""

from __future__ import annotations

import asyncio
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DOCS = [
    REPO / name
    for name in ("README.md", "CLAUDE.md", ".claude-plugin/README.md", ".claude-plugin/plugin.json")
]
REMOVED_COMMANDS = ("recap", "continue", "patterns", "reanalyze")

_TOOL_COUNTS = re.compile(
    r"(\d+)(?:\*\*)?\s+(?:active |listed )?MCP tools|(\d+) active tools|of (?:the )?(\d+) tools"
)
_TEST_COUNTS = re.compile(r"tests-(\d+)%20passing|(\d+)\s+(?:unit )?tests (?:passing|in the suite)")


def _counts(pattern: re.Pattern[str], text: str) -> list[int]:
    return [int(next(g for g in m.groups() if g)) for m in pattern.finditer(text)]


def problems(text: str, *, tools: int, tests: int, retired: set[str]) -> list[str]:
    """Every claim in `text` that the code contradicts."""
    found = [
        f"says {n} MCP tools; there are {tools}" for n in _counts(_TOOL_COUNTS, text) if n != tools
    ]
    found += [
        f"says {n} tests; there are {tests}" for n in _counts(_TEST_COUNTS, text) if n != tests
    ]
    # Explaining a retired name is fine; presenting it as a tool to use is not.
    for name in sorted(retired):
        if re.search(rf"^\s*[-*] \*\*`{name}`|(?<!n't )\b(?:[Uu]se|[Cc]all) `{name}\b", text, re.M):
            found.append(f"presents the retired tool {name} as current")
    for name in REMOVED_COMMANDS:
        if re.search(rf"^\s*longhand {name}\b", text, re.M):
            found.append(f"shows the removed command: longhand {name}")
    return found


def collected_test_count() -> int | None:
    """Ask pytest, since parametrized cases are why grepping `def test_` lies."""
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"],
        cwd=REPO,
        capture_output=True,
        text=True,
    ).stdout
    match = re.search(r"^(\d+) tests collected", out, re.M)
    return int(match.group(1)) if match else None


def main(args: list[str]) -> int:
    sys.path.insert(0, str(REPO))
    from longhand import mcp_server

    tests = collected_test_count()
    if tests is None:
        print("could not count the tests; is pytest installed?", file=sys.stderr)
        return 2
    paths: list[Path] = []
    for arg in map(Path, args):
        paths += sorted(arg.rglob("*.md")) if arg.is_dir() else [arg]
    if not args:
        paths = DOCS
    if not paths:
        print("no Markdown files found there", file=sys.stderr)
        return 2
    failed = False
    for path in paths:
        for problem in problems(
            path.read_text(encoding="utf-8"),
            tools=len(asyncio.run(mcp_server.list_tools())),
            tests=tests,
            retired=set(mcp_server._RETIRED_TOOLS),
        ):
            failed = True
            print(f"{path}: {problem}")
    if not failed:
        print(f"{len(paths)} file(s) agree with the code")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
