"""Argv-only git wrapper for the backup repository.

Every call is a list-form argv, never a shell string, and carries
``-c protocol.ext.allow=never`` so a remote can never name a transport helper
that runs commands. ``--`` precedes every remote or path the user supplied.
Failures surface as :class:`GitError`; credentials embedded in a URL
(``https://user:token@host/…``) are masked in its text so nothing key-shaped
reaches a terminal or a log through a git message.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from contextlib import suppress
from pathlib import Path

from longhand.private_dir import make_private_dir, tighten_dir

DEFAULT_BRANCH = "main"
# As a gitattributes rule: every file, no line-ending conversion.
NO_EOL_CONVERSION = "* -text"
IDENTITY_NAME = "Longhand backup"
IDENTITY_EMAIL = "backup@longhand.invalid"

_EXT_GUARD = ("-c", "protocol.ext.allow=never")
# Never let the caller's shell point git at another repository or index.
_STRIPPED_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
_GH_TIMEOUT_SECONDS = 60

_URL_RE = re.compile(r"^(?:https|ssh|file)://\S+$")
_SCP_RE = re.compile(r"^[\w.-]+@[\w.-]+:\S+$")
_USERINFO_RE = re.compile(r"://[^/\s]+@")  # greedy: a password may itself hold an @
_GITHUB_RE = re.compile(
    r"^(?:https://(?:[^/@\s]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"([\w.-]+)/([\w.-]+?)(?:\.git)?/?$"
)


def redact_remote(remote: str) -> str:
    """Mask ``scheme://user:token@host`` userinfo; ``git@host:path`` is left alone."""
    return _USERINFO_RE.sub("://***@", remote)


class GitError(RuntimeError):
    """A git or gh call failed. ``stderr`` holds the tool's output, credentials masked."""

    def __init__(self, message: str, *, stderr: str = "") -> None:
        self.stderr = redact_remote(stderr)
        detail = self.stderr.strip()
        super().__init__(f"{message}: {detail}" if detail else message)


def git_executable() -> str | None:
    return shutil.which("git")


def validate_remote(remote: str) -> str:
    """Return the stripped remote or raise ``ValueError`` with the reason."""
    remote = remote.strip()
    if not remote:
        raise ValueError("remote is empty")
    if remote.startswith("-"):
        raise ValueError("remote may not start with '-'")
    if "::" in remote:
        raise ValueError("remote transport helpers (ext::, …) are not allowed")
    # ssh://git@host needs its user name; an https one may be a token on its own.
    login = _USERINFO_RE.search(remote) if _URL_RE.match(remote) else None
    if login and (not remote.startswith("ssh://") or ":" in login.group(0)[3:]):
        raise ValueError(
            "a remote may not contain a password or token, because it would be saved in "
            "plain text. Remove everything between :// and @, then let git's credential "
            "helper sign you in (gh auth setup-git does this for GitHub), or use SSH"
        )
    if _URL_RE.match(remote) or _SCP_RE.match(remote) or Path(remote).is_absolute():
        return remote
    raise ValueError(
        "remote must be https://…, ssh://…, file://…, user@host:path, or an absolute path"
    )


def github_owner_repo(remote: str) -> str | None:
    """``owner/repo`` for a github.com remote in any of its usual forms, else ``None``."""
    match = _GITHUB_RE.match(remote.strip())
    if match is None:
        return None
    return f"{match.group(1)}/{match.group(2)}"


def _run_gh(gh: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [gh, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=_GH_TIMEOUT_SECONDS,
    )


def github_visibility(owner_repo: str, *, gh: str | None = None) -> str | None:
    """``private`` / ``public`` / ``internal`` per ``gh``; ``None`` when it cannot be determined."""
    gh = gh or shutil.which("gh")
    if gh is None:
        return None
    try:
        proc = _run_gh(
            gh, "repo", "view", owner_repo, "--json", "visibility", "--jq", ".visibility"
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip().lower() or None


def github_create_private(owner_repo: str, *, gh: str | None = None) -> None:
    gh = gh or shutil.which("gh")
    if gh is None:
        raise GitError("gh is not installed; create the private repository yourself and re-run")
    try:
        proc = _run_gh(gh, "repo", "create", owner_repo, "--private")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"could not run gh: {exc}") from exc
    if proc.returncode != 0:
        raise GitError("gh repo create failed", stderr=proc.stderr)


def _subcommand(argv: list[str]) -> str:
    index = 1
    while index < len(argv) and argv[index] in ("-c", "-C"):
        index += 2
    return argv[index] if index < len(argv) else "?"


def _run_git(argv: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if key not in _STRIPPED_ENV}
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env
        )
    except OSError as exc:
        raise GitError(f"could not run git: {exc}") from exc
    if check and proc.returncode != 0:
        raise GitError(
            f"git {_subcommand(argv)} failed (exit {proc.returncode})", stderr=proc.stderr
        )
    return proc


def _require_git(git: str | None) -> str:
    exe = git or git_executable()
    if exe is None:
        raise GitError("git is not installed (not found on PATH)")
    return exe


class GitRepo:
    """One working clone. Every method shells out to ``git -C <path>`` with the ext guard."""

    def __init__(self, path: Path, *, git: str | None = None) -> None:
        self.path = Path(path)
        self._git = git

    @property
    def git(self) -> str:
        return _require_git(self._git)

    def run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return _run_git([self.git, *_EXT_GUARD, "-C", str(self.path), *args], check=check)

    def exists(self) -> bool:
        return (self.path / ".git").exists()

    @classmethod
    def init(cls, path: Path, remote: str, *, git: str | None = None) -> GitRepo:
        repo = cls(path, git=git)
        make_private_dir(repo.path)
        tighten_dir(repo.path)
        repo.run("init", "-q")
        repo.run("symbolic-ref", "HEAD", f"refs/heads/{DEFAULT_BRANCH}")
        repo.run("remote", "add", "origin", "--", remote)
        repo.configure()
        return repo

    @classmethod
    def clone(cls, remote: str, path: Path, *, git: str | None = None) -> GitRepo:
        repo = cls(path, git=git)
        # Private before anything is in it: git would create it under the umask.
        existed = repo.path.is_dir()
        make_private_dir(repo.path)
        tighten_dir(repo.path)
        # Configured before the first checkout: by then a global core.autocrlf
        # (Git for Windows sets it) would already have rewritten every line ending.
        clone_args = ("clone", "-q", "--no-checkout", "--", remote, str(repo.path))
        try:
            _run_git([repo.git, *_EXT_GUARD, *clone_args])
        except GitError:
            if not existed:
                with suppress(OSError):
                    repo.path.rmdir()
            raise
        repo.configure()
        if repo.head() is not None:
            repo.run("reset", "-q", "--hard")
        return repo

    @staticmethod
    def remote_has_commits(remote: str, *, git: str | None = None) -> bool:
        """True when the remote has at least one branch. Raises when it cannot be reached."""
        proc = _run_git([_require_git(git), *_EXT_GUARD, "ls-remote", "--heads", "--", remote])
        return proc.stdout.strip() != ""

    def configure(self) -> None:
        """Repo-local settings the backup relies on; safe to re-run on an adopted clone."""
        self.run("config", "core.autocrlf", "false")
        # Outranks the user's own attributes file, and works before (or without)
        # the .gitattributes the backup itself carries.
        attributes = (
            self.path / self.run("rev-parse", "--git-path", "info/attributes").stdout.strip()
        )
        rules = attributes.read_text(encoding="utf-8") if attributes.exists() else ""
        if rules.splitlines()[-1:] != [NO_EOL_CONVERSION]:  # the last matching rule wins
            attributes.parent.mkdir(parents=True, exist_ok=True)
            if rules and not rules.endswith("\n"):
                rules += "\n"
            attributes.write_bytes(f"{rules}{NO_EOL_CONVERSION}\n".encode())
        self.run("config", "commit.gpgsign", "false")
        self._ensure_identity()
        tighten_dir(self.path)  # an adopted clone may predate this

    def _ensure_identity(self) -> None:
        if self.run("config", "user.email", check=False).stdout.strip():
            return
        self.run("config", "user.name", IDENTITY_NAME)
        self.run("config", "user.email", IDENTITY_EMAIL)

    def current_branch(self) -> str:
        name = self.run("symbolic-ref", "--short", "-q", "HEAD", check=False).stdout.strip()
        return name or "HEAD"

    def head(self) -> str | None:
        sha = self.run("rev-parse", "--verify", "-q", "HEAD", check=False).stdout.strip()
        return sha or None

    def fetch_and_ff(self) -> str:
        """Fetch origin and bring the branch in line with it.

        Returns ``"unchanged"`` (the remote has nothing new, or no branch yet),
        ``"fast-forward"`` (the remote was ahead and the clone caught up), or
        ``"reset"`` (both sides had moved: the clone now matches the remote and
        its own commits are gone). Dropping local commits loses nothing: every
        session in them lives in the local store, and the next export writes it
        again, merged with whatever the remote holds. Never rebasing means a
        derived file such as ``manifest.json`` can never leave the clone stuck
        in a conflict.
        """
        branch = self.current_branch()
        if branch == "HEAD":
            raise GitError("the backup repository is on a detached HEAD")
        self.run("fetch", "-q", "origin")
        upstream = f"refs/remotes/origin/{branch}"
        if self.run("rev-parse", "--verify", "-q", upstream, check=False).returncode != 0:
            return "unchanged"
        before = self.head()
        if before is None:
            self.run("merge", "-q", "--ff-only", upstream)
            return "fast-forward"
        if self.run("merge-base", "--is-ancestor", "HEAD", upstream, check=False).returncode == 0:
            self.run("merge", "-q", "--ff-only", upstream)
            return "fast-forward" if self.head() != before else "unchanged"
        if self.run("merge-base", "--is-ancestor", upstream, "HEAD", check=False).returncode == 0:
            return "unchanged"
        self.run("reset", "-q", "--hard", upstream)
        return "reset"

    def unpushed_commits(self) -> int:
        """Commits on the current branch that origin does not have yet (0 when unborn)."""
        if self.head() is None:
            return 0
        upstream = f"refs/remotes/origin/{self.current_branch()}"
        if self.run("rev-parse", "--verify", "-q", upstream, check=False).returncode == 0:
            proc = self.run("rev-list", "--count", f"{upstream}..HEAD", check=False)
        else:
            proc = self.run("rev-list", "--count", "HEAD", check=False)
        try:
            return int(proc.stdout.strip() or 0)
        except ValueError:
            return 0

    def add_all(self) -> None:
        self.run("add", "-A", "--", ".")

    def has_changes(self) -> bool:
        return self.run("status", "--porcelain").stdout.strip() != ""

    def commit(self, message: str) -> bool:
        """Commit the index. False when nothing is staged."""
        if self.run("diff", "--cached", "--quiet", check=False).returncode == 0:
            return False
        self.run("commit", "-q", "-m", message)
        return True

    def push(self) -> None:
        self.run("push", "-q", "-u", "origin", "HEAD")

    def git_dir_bytes(self) -> int:
        total = 0
        for root, _dirs, files in os.walk(self.path / ".git"):
            for name in files:
                try:
                    total += os.lstat(os.path.join(root, name)).st_size
                except OSError:
                    continue
        return total
