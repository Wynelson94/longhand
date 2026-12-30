"""Owner-only directories for the archive, which holds transcripts verbatim."""

from __future__ import annotations

from pathlib import Path


def make_private_dir(path: Path) -> None:
    """Create ``path`` and every missing parent as 0700; leave existing ones alone.

    ``Path.mkdir(parents=True, mode=0o700)`` gives the mode to the last
    directory only. Creating ``~/.longhand/logs`` that way on a fresh machine
    leaves ``~/.longhand`` itself at the default umask, usually world-readable.
    """
    if path.is_dir():
        return
    make_private_dir(path.parent)
    path.mkdir(mode=0o700, exist_ok=True)


def tighten_dir(path: Path) -> None:
    """Take away group and other access to ``path``. Never raises.

    A directory owned by someone else, or a filesystem without modes, stays as it is.
    """
    try:
        mode = path.stat().st_mode & 0o777
        if mode & 0o077:
            path.chmod(mode & 0o700)
    except OSError:
        pass
