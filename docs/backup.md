# Backing the archive up to git

Longhand keeps your whole history in one SQLite file. On most machines that
is the only copy: Claude Code deletes old transcripts, and most sessions in a
mature archive no longer exist anywhere else. `longhand backup` writes the
verbatim record of every session into a git repository you own and pushes
it, so a crashed or replaced computer does not take the history with it.
`longhand restore` brings it back.

It is opt-in. Nothing leaves this machine until you have read what would be
uploaded and typed `yes`. Needs Longhand 1.3.0 or newer, and `git` on your
PATH.

## Set up in three commands

```sh
longhand backup init --remote git@github.com:you/longhand-backup.git   # consent screen, then type yes
longhand backup --dry-run                                               # the plan: sessions, bytes, what gets masked
longhand backup                                                          # the first upload
```

`init` validates the remote, checks that it is private, measures the archive,
and prints exactly what would be uploaded. For example:

```
Longhand backup — what leaves this machine

  Remote:        git@github.com:you/longhand-backup.git
  Repo clone:    /Users/you/.longhand/backup
  Sessions:      879 (873 Claude Code, 6 Codex)
  Upload size:   2.4 GB of transcript text (about 924.6 MB once git compresses it)
  Content:       verbatim transcripts — prompts, thinking, tool output, file contents
  Encryption:    none (whoever hosts the remote can read it)
  Secrets:       secret-shaped strings are masked in the copy — github_token: 9, ssh_private_key: 7 (14 sessions)
  Local store:   unchanged (redact.enabled = False)

Nothing is uploaded until you type yes.
```

Then it creates the clone (or clones the remote when it already has commits)
and writes `backup.enabled` to `config.json` in the data directory
(`~/.longhand/` by default). Nothing has been uploaded yet; `longhand backup`
does that.

`--remote` accepts `https://…`, `ssh://…`, `git@host:path`, `file://…`, or
an absolute path (an external drive or a NAS mount). A remote that starts
with `-` or names a transport helper (`ext::`) is refused. `--path` puts the
clone somewhere other than `<data dir>/backup`. `--yes` accepts the consent
text without a prompt, for scripts, and stands in for the `private`
attestation below; without a terminal and without `--yes`, `init` prints the
text and refuses. `init` refuses a `--path` that holds another repository or
is not empty, and every run refuses a clone whose origin is not the remote
you named at `init`.

### Private only

A GitHub remote must be private. When `gh` is installed and signed in, `init`
asks it; a public or organization-internal repository is refused outright.
`--create` runs `gh repo create <owner>/<repo> --private` first. When the
visibility cannot be checked (no `gh`, or a remote that is not on GitHub),
`init` says so and asks you to type `private` as well; `--yes` skips that
prompt too. `GitHub.com`, `www.github.com`, `ssh.github.com`, and an SSH
`Host` alias for GitHub all count as GitHub.

The same check runs again before every push. If the repository has been made
public or internal since, nothing more is pushed: the run fails, `longhand
doctor` shows why, and the commits wait in the clone until the repository is
private again. What was pushed before stays on GitHub. When `gh` gives no
answer the push goes ahead.

## What is uploaded

- **Every session's transcript, verbatim**, reconstructed line by line from
  what Longhand stored: prompts, thinking blocks, tool calls and their
  output, the full before and after of every file edit. Claude Code sessions
  and Codex rollouts both.
- **`config.json`**, minus the `backup` section (the clone path is
  machine-specific).
- A `README.md` explaining the layout and how to restore, a `manifest.json`
  with the format version and the session count, a `.gitignore` for the
  working files a run may leave behind, and a `.gitattributes` that stops git
  from converting line endings.

Nothing is encrypted. Whoever can read the remote can read your sessions.
Encryption at rest is a follow-up; until then, treat the repository like the
archive itself.

Layout:

```
sessions/claude/2026/04/<session-id>/session.json
sessions/claude/2026/04/<session-id>/transcript.jsonl        (or transcript.part-0001.jsonl …)
sessions/codex/2026/09/<thread-id>/session.json
sessions/codex/2026/09/<thread-id>/rollout.jsonl             (or rollout.part-0001.jsonl …)
```

Sessions are bucketed by the month they started (`undated/` when the start
time is unknown). Transcripts over 40 MB are split into parts on line
boundaries, under GitHub's 50 MiB warning and well under its 100 MiB block.
The first upload is committed and pushed in batches of about 500 MB of
transcript text, so a long upload that is interrupted keeps what it had
already pushed. When commits have piled up past about 1 GB (after failed
pushes, or `--no-push` runs), they are pushed one at a time, because GitHub
refuses a push over 2 GB.

Lines are never cut, so a single transcript line over 100 MiB cannot go to
GitHub. That session is reported and skipped, and the others are backed up.

### Secrets are masked in the copy

Every string matching one of `longhand redact`'s patterns (API keys, GitHub
and Slack and Stripe tokens, AWS keys, private-key headers, database URLs
with passwords, JWTs, SSNs, card numbers that pass the Luhn check) is
replaced in the uploaded copy with the same mask `longhand redact` uses:
`ghp_…AAAA (len=40)`. Private-key blocks are masked whole in the copy, header
to footer (`longhand redact` masks only the header line locally; the copy
leaves the machine, so it gets more). The local store is never changed. The
consent screen, `--dry-run`, and every run print counts per pattern and the
number of sessions touched; values are never printed.

`longhand backup --no-mask` uploads verbatim. It needs a terminal and asks
you to type `verbatim`. Mixing masked and verbatim runs leaves near-duplicate
lines for the same event in the repository, and restore keeps both: the
parser gives the second copy a `#1`-suffixed event id, so the restored
session holds that event twice, one copy masked and one verbatim.

## Day to day

```sh
longhand backup            # export what changed, commit, push
longhand backup --no-push  # commit into the clone; no push, and no network at all
longhand backup status     # remote, clone, pending sessions, last push, last error, masks
longhand backup auto on    # let the scheduled reconciler push, at most once an hour
longhand backup disable    # off; the clone and the remote keep what was pushed
```

Only sessions whose event count, last event, or ingest time moved since the
last run are exported. A live-tailed session grows between runs and is
re-exported; git stores the difference.

**Auto mode** runs at the end of every `longhand reconcile --fix` pass that
gets the ingest lock (a pass that finds another ingest running exits first),
which is what `longhand schedule install-reconciler` schedules every 30
minutes on macOS. It backs up at most once an hour, only when something
changed, with masking always on. Network and git failures go to
`~/.longhand/logs/backup.log` and never affect the reconciler. `longhand
doctor` shows a `Backup` row: `off`, `on · never pushed`, `on · last push
12 min ago`, `auto · last push 2 h ago`, or `on · last run FAILED 3 h ago: …`
with the reason: a session that failed to export, a fetch or push that
failed, an exception mid-run, or a clone the run refused to use (missing, an
origin that isn't `backup.remote`, or not a Longhand backup). The next
successful run clears it, and `backup status` has the full message. A run
refused because another one holds the lock is not a failure and is not
recorded there; auto mode logs it to `logs/backup.log`.

**A failed push** is reported, not raised: the commits stay in the clone and
the next run pushes them, or, if the remote moved in between, exports those
sessions again (see below). `backup status` shows the unpushed count. **A
session that fails to export** is reported, skipped, and tried again next
run; the rest of the run goes on.

### More than one machine

Every run that pushes fetches first (`--no-push` stays offline). When the
remote moved and this clone also holds commits of its own, the clone is reset
to the remote and the sessions from its own commits are exported again from
the local store, which is the source of truth; nothing is rebased, so a
derived file such as `manifest.json` can
never leave the clone stuck in a conflict. The local state file is checked
against the clone on every run, so a re-created clone, a new `--path`, or a
reset never hides a session that is not in the repository. A session in the
repository only ever grows: when two machines hold different copies
of the same session, the union is written (the repository's lines first,
then the lines only this machine had), and a copy that is a subset of what
the repository holds changes nothing. A restored machine that keeps backing
up therefore adds nothing until a session actually changes. Two runs on one
machine never overlap: while one holds `backup.lock`, a second stops at once
with "another backup run is in progress (pid N); try again later", exit 1.

## Restore

```sh
pip install -U longhand
longhand restore --from git@github.com:you/longhand-backup.git --skip-analysis
longhand backup init --remote git@github.com:you/longhand-backup.git   # keep backing up from here
```

`restore` clones the remote into `<data dir>/backup` (or uses a clone you
point it at), parses every transcript with the current parser, and ingests
it under the ingest lock. Vectors and the derived tables (episodes,
segments, outcomes, projects) are rebuilt by the ingest pipeline;
`--skip-analysis` defers the analysis so you can run `longhand analyze --all`
later. `config.json` is restored only when this data dir has none.

The store decides what is imported. A session it lacks comes in whole, one it
holds in part gets only the missing events, and one it holds in full is
skipped, so a second `restore` adds nothing. Rows already in the store are
never replaced: the repository's copy is usually masked, and your verbatim
text stays. To check all this, every `restore` reads the whole repository.

What comes back is the record, not the rows. Restore is the current parser's
view of the transcripts, exactly as `analyze --all` is the current
extractors' view: lines that older parser versions stored as auxiliary
events and the current one skips stay in the backup verbatim but do not
become rows, duplicate rows collapse, and event ids may differ from the
originals. No stored record cites event ids; an id you noted before a
restore (an MCP `at_event_id`, say) may not resolve afterwards.

## Not backed up

- The Chroma vector index and every derived table. They are rebuilt on
  restore.
- `file_snapshot` events whose session id is empty (a parser gap tracked
  separately); they belong to no session.
- The update-check cache, logs, and the ingest lock.

## Files on this machine

| Path | What |
|---|---|
| `~/.longhand/backup/` | the clone (`--path` moves it) |
| `~/.longhand/backup-state.json` | per-session marks from the last run, owner-readable only; never in the repository |
| `<clone>/.staging/` | transient working files, inside the clone and ignored by its `.gitignore`, removed at the end of every run |
| `~/.longhand/backup.lock` | held for the duration of a run |
| `~/.longhand/backup-restore/` | transient, joins split parts during a restore |
| `~/.longhand/logs/backup.log` | auto-mode outcomes and failures |

The `backup` section of `config.json` holds `enabled`, `remote`, `path`,
and `auto`. `longhand config --set backup.auto=true` sets the same key as
`backup auto on`, which also checks that backups are enabled first.
Both use the selected store. An explicit `--data-dir` takes precedence over
`LONGHAND_DATA_DIR`, which defaults to `~/.longhand` when unset.
`remote` and `path` are written only by `init`, after its consent screen,
and `enabled` by `init` and `backup disable`; `config --set` refuses all
three.

## How git is called

Every git call is a list-form argv with `-c protocol.ext.allow=never`, and
`--` precedes every remote or path git takes as a positional argument (a
clone path is otherwise the value of `-C`); nothing goes through a shell.
`backup init` and `restore --from` refuse a URL with a login in it
(`https://user:token@host/…`), because it would be saved in plain text in
`config.json` and in the clone's `.git/config`. Use git's credential helper
(`gh auth setup-git` for GitHub) or SSH. If an older version saved one, run
`backup init` again with the clean URL, then revoke the token. Such a URL is
masked in every message Longhand prints. See SECURITY.md.

The clone's directory is readable by you alone (0700), wherever `--path`
puts it.
