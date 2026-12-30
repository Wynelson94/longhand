"""GitHub-specific guards for ``longhand backup``: which remotes count as GitHub (#116),
the visibility check before every push (#116), and GitHub's size limits (#118).

``gh`` and ``ssh`` are always faked; git is real, against a bare repository
under ``tmp_path``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from longhand.backup import gitrepo, service
from longhand.backup.export import LineTooLargeError, write_session_files
from longhand.backup.gitrepo import GitError, GitRepo, git_executable, github_owner_repo
from longhand.backup.service import BackupConfig, run_backup
from longhand.backup.state import BackupState

from .test_backup_service import _bare_subjects, _ingest, _session_file

pytestmark = [
    pytest.mark.skipif(git_executable() is None, reason="git is not installed"),
    pytest.mark.usefixtures("isolated_git_config"),
]


# ─── Which remotes are GitHub ─────────────────────────────────────────────────


@pytest.fixture
def ssh_config(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Host alias → HostName, as ``ssh -G`` would report them."""
    aliases: dict[str, str] = {}

    def fake(host: str) -> str:
        return aliases.get(host, host)

    monkeypatch.setattr(gitrepo, "_ssh_hostname", fake)
    return aliases


@pytest.mark.parametrize(
    "remote",
    [
        "https://GitHub.com/o/r.git",
        "https://www.github.com/o/r",
        "https://github.com:443/o/r",
        "git@GitHub.com:o/r.git",
        "org-123@github.com:o/r.git",
        "git@ssh.github.com:o/r.git",
        "ssh://git@ssh.github.com/o/r.git",
        "ssh://git@ssh.github.com:443/o/r.git",
        "ssh://github.com/o/r",
    ],
)
def test_every_spelling_of_github_is_recognised(remote: str, ssh_config: dict[str, str]) -> None:
    assert github_owner_repo(remote) == "o/r"


def test_an_ssh_alias_for_github_is_recognised(ssh_config: dict[str, str]) -> None:
    ssh_config.update({"gh-work": "github.com", "gh-443": "ssh.github.com", "lab": "gitlab.com"})

    assert github_owner_repo("git@gh-work:o/r.git") == "o/r"
    assert github_owner_repo("ssh://git@gh-443/o/r.git") == "o/r"
    assert github_owner_repo("git@lab:o/r.git") is None
    assert github_owner_repo("git@unknown:o/r.git") is None


@pytest.mark.parametrize(
    "remote",
    [
        "https://github.com.evil.example/o/r",
        "https://notgithub.com/o/r",
        "https://evil.example/github.com/o/r",
        "https://gh-work/o/r",  # ssh aliases mean nothing to https
        "https://github.com/o/r/extra",
        "https://[broken/o/r",
    ],
)
def test_lookalikes_are_not_github(remote: str, ssh_config: dict[str, str]) -> None:
    ssh_config["gh-work"] = "github.com"
    assert github_owner_repo(remote) is None


def test_ssh_hostname_argv_and_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        assert "shell" not in kwargs
        return subprocess.CompletedProcess(argv, 0, "user git\nhostname github.com\nport 22\n", "")

    monkeypatch.setattr(gitrepo.shutil, "which", lambda name, **kw: f"/bin/{name}")
    monkeypatch.setattr(gitrepo.subprocess, "run", fake_run)
    assert gitrepo._ssh_hostname("gh-work") == "github.com"
    assert calls == [["/bin/ssh", "-G", "--", "gh-work"]]

    def broken(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr(gitrepo.subprocess, "run", broken)
    assert gitrepo._ssh_hostname("gh-work") is None
    monkeypatch.setattr(gitrepo.shutil, "which", lambda name, **kw: None)
    assert gitrepo._ssh_hostname("gh-work") is None


def test_gh_is_found_outside_a_scheduled_jobs_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """launchd runs the reconciler without Homebrew on PATH; auto mode still needs gh."""
    folder = tmp_path / "homebrew"
    folder.mkdir()
    gh = folder / ("gh.exe" if gitrepo.os.name == "nt" else "gh")
    gh.write_text("")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    monkeypatch.setattr(gitrepo, "_GH_FALLBACK_DIRS", (str(folder),))

    found = gitrepo._gh_executable()

    assert found is not None and Path(found).parent == folder
    monkeypatch.setattr(gitrepo, "_GH_FALLBACK_DIRS", ())
    assert gitrepo._gh_executable() is None


# ─── The run, against a remote that counts as GitHub ──────────────────────────


@pytest.fixture
def env(temp_store: Any, tmp_path: Path, bare_remote: Path, monkeypatch: pytest.MonkeyPatch):
    """A working clone whose bare remote is treated as github.com/o/r, private."""
    monkeypatch.setattr("longhand.parser.redaction_enabled", lambda: False)
    repo = GitRepo.init(tmp_path / "backup", str(bare_remote))
    BackupConfig(enabled=True, remote=str(bare_remote), path=str(repo.path)).save(
        temp_store.data_dir
    )
    answers = SimpleNamespace(visibility="private", asked=0)

    def visibility(owner_repo: str, **kw: Any) -> str | None:
        assert owner_repo == "o/r"
        answers.asked += 1
        return answers.visibility

    monkeypatch.setattr(service, "github_owner_repo", lambda remote: "o/r")
    monkeypatch.setattr(service, "github_visibility", visibility)
    return SimpleNamespace(
        store=temp_store,
        sqlite=temp_store.sqlite,
        data_dir=temp_store.data_dir,
        bare=bare_remote,
        repo=repo,
        tmp=tmp_path,
        github=answers,
    )


@pytest.mark.parametrize("visibility", ["public", "internal"])
def test_a_repo_others_can_read_gets_no_push(env: Any, visibility: str) -> None:
    _ingest(env.store, _session_file(env.tmp, "s-one", "one"))
    env.github.visibility = visibility

    report = run_backup(env.sqlite, env.data_dir)

    assert report.pushed is False
    assert report.error is not None and visibility.upper() in report.error
    assert _bare_subjects(env.bare) == []
    assert env.repo.unpushed_commits() == 1  # kept, for when it is private again
    assert visibility.upper() in (BackupState.load(env.data_dir).last_error or "")
    assert "FAILED" in service.backup_status_line(env.data_dir)

    env.github.visibility = "private"
    again = run_backup(env.sqlite, env.data_dir)

    assert (again.pushed, again.error) == (True, None)
    assert len(_bare_subjects(env.bare)) == 1


def test_a_repo_made_public_mid_run_stops_the_next_batch(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ingest(env.store, _session_file(env.tmp, "s-one", "one"))
    _ingest(env.store, _session_file(env.tmp, "s-two", "two"))
    answers = iter(["private", "public"])
    monkeypatch.setattr(service, "github_visibility", lambda owner_repo, **kw: next(answers))

    report = run_backup(env.sqlite, env.data_dir, batch_bytes=1)

    assert report.commits == 2
    assert report.pushed is False
    assert len(_bare_subjects(env.bare)) == 1


def test_an_unknown_visibility_does_not_block_the_push(env: Any) -> None:
    _ingest(env.store, _session_file(env.tmp, "s-one", "one"))
    env.github.visibility = None

    report = run_backup(env.sqlite, env.data_dir)

    assert (report.pushed, report.error) == (True, None)


def test_gh_is_asked_only_when_there_is_something_to_push(env: Any) -> None:
    _ingest(env.store, _session_file(env.tmp, "s-one", "one"))

    run_backup(env.sqlite, env.data_dir, push=False)
    assert env.github.asked == 0
    run_backup(env.sqlite, env.data_dir)
    assert env.github.asked == 1
    run_backup(env.sqlite, env.data_dir)
    assert env.github.asked == 1


# ─── Size limits ──────────────────────────────────────────────────────────────


def test_a_line_over_the_file_limit_is_refused(tmp_path: Path) -> None:
    lines = ["a" * 10, "b" * 50]

    with pytest.raises(LineTooLargeError):
        write_session_files(lines, tmp_path / "x", "t", part_bytes=20, max_file_bytes=50)

    at_limit = write_session_files(lines, tmp_path / "y", "t", part_bytes=20, max_file_bytes=51)
    assert at_limit.lines == 2
    unlimited = write_session_files(lines, tmp_path / "z", "t", part_bytes=20)
    assert unlimited.sha256 == at_limit.sha256


def test_a_session_github_would_reject_never_reaches_a_commit(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "GITHUB_MAX_FILE_BYTES", 5_000)
    _ingest(env.store, _session_file(env.tmp, "s-huge", "x" * 6_000))
    _ingest(env.store, _session_file(env.tmp, "s-ok", "fine"))

    report = run_backup(env.sqlite, env.data_dir)

    assert (report.added, report.failed, report.pushed) == (1, 1, True)
    assert report.error is not None and "s-huge" in report.error and "GitHub" in report.error
    files = env.repo.run("ls-tree", "-r", "--name-only", "HEAD").stdout
    assert "s-ok" in files and "s-huge" not in files


def test_the_file_limit_is_githubs_only(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "GITHUB_MAX_FILE_BYTES", 5_000)
    monkeypatch.setattr(service, "github_owner_repo", lambda remote: None)
    _ingest(env.store, _session_file(env.tmp, "s-huge", "x" * 6_000))

    report = run_backup(env.sqlite, env.data_dir)

    assert (report.added, report.failed, report.error) == (1, 0, None)
    assert env.github.asked == 0


def _pushes(repo: GitRepo, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    seen: list[tuple[str, ...]] = []
    real = GitRepo.run

    def spy(self: GitRepo, *args: str, check: bool = True) -> Any:
        if args[0] == "push":
            seen.append(args)
        return real(self, *args, check=check)

    monkeypatch.setattr(GitRepo, "run", spy)
    return seen


def _three_commits(repo: GitRepo) -> None:
    for name in ("one", "two", "three"):
        (repo.path / name).write_text(name)
        repo.add_all()
        repo.commit(name)


def test_a_large_backlog_is_pushed_one_commit_at_a_time(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _three_commits(env.repo)
    seen = _pushes(env.repo, monkeypatch)
    monkeypatch.setattr(gitrepo, "SINGLE_PUSH_BYTES", 1)

    env.repo.push()

    assert len(seen) == 3
    assert _bare_subjects(env.bare) == ["three", "two", "one"]
    assert env.repo.unpushed_commits() == 0


def test_a_small_backlog_is_one_push(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _three_commits(env.repo)
    seen = _pushes(env.repo, monkeypatch)

    env.repo.push()

    assert len(seen) == 1
    assert _bare_subjects(env.bare) == ["three", "two", "one"]


def test_a_backlog_push_that_fails_midway_keeps_what_got_through(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _three_commits(env.repo)
    monkeypatch.setattr(gitrepo, "SINGLE_PUSH_BYTES", 1)
    real = GitRepo.run
    pushes = 0

    def flaky(self: GitRepo, *args: str, check: bool = True) -> Any:
        nonlocal pushes
        if args[0] == "push":
            pushes += 1
            if pushes == 2:
                raise GitError("git push failed")
        return real(self, *args, check=check)

    monkeypatch.setattr(GitRepo, "run", flaky)
    with pytest.raises(GitError):
        env.repo.push()

    assert _bare_subjects(env.bare) == ["one"]
    assert env.repo.unpushed_commits() == 2
