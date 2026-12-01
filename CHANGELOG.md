# Changelog

## 0.4.0

HalfWild is now a dispatcher only. It selects issues, respects dependencies, chooses the agent, model and login, and watches the tracker. The agent does the work, with its own tools and access, and the tracker decides when an issue is finished.

### Changed
- Agents run in the operator's environment, in a fresh clone on branch `halfwild/N` (continuing the branch if it exists), and do whatever the issue asks: commits, pushes, reviews, comments and closing the issue.
- An agent ends each turn with a status: `done`, `continue` (with a checkpoint), `blocked`, a dependency or a consultation request. HalfWild reads nothing else.
- An issue is `done` when it is closed on the tracker. A reopened or relabelled issue is picked up again.
- Permission flags are the operator's: the new per-agent `args` setting is passed straight to the CLI, and HalfWild adds none of its own.
- The default agent timeout is now 3600 seconds. `halfwild doctor` checks git, tracker access and that each CLI starts.
- The tracker client is read-only. HalfWild's token only needs to read issues and clone.

### Added
- `max_turns` per project (default 5) bounds consecutive `continue` turns.
- `halfwild requeue PROJECT ISSUE --reason ...` gives a held, handed-off or failed issue another turn.
- `exclusive = true` on an authentication profile serializes turns for CLIs that rotate refresh tokens.
- Each run keeps the assignment (`request.txt`) and the agent's full output (`agent.log`).

### Removed
- The edit contract, source-context packing and HalfWild's own test runs (`context`, `editable`, `test`, `test_timeout`, `max_attempts`).
- HalfWild's branches, reviews, notes, automatic merging and issue closure (`auto_merge`, `min_approvals`, `required_checks`).
- The bubblewrap sandbox and agent `mounts`.

### Upgrading
Remove the settings listed above; the controller reports any that remain. Jobs left in `publishing` or `merging` are held for the operator, and `review` jobs become `handed_off`. See [docs/recovery.md](docs/recovery.md#upgrading-from-03).

## 0.3.1

### Fixed
- `doctor` prints its summary line when bubblewrap is missing or cannot start, instead of stopping after the bubblewrap notice.

## 0.3.0

### Added
- Antigravity CLI adapter (`antigravity`), so a Google AI subscription can work the backlog. The request is sent on stdin, slash-command expansion is disabled, and a provider location refusal holds the login profile instead of failing the issue.
- Self-hosted GitLab and GitHub Enterprise Server through a per-project `host`.
- `halfwild status --table` for a readable summary of tracked issues.
- Opt-in `max_attempts` per project: a rejected fix returns to the queue with the rejection reason and test output, up to the limit.
- Per-project `test_timeout`, and `runs/RUN/verify.log` with the tail of the verifier's output.
- `pyproject.toml` (installable with pip or pipx) and GitHub Actions CI on Python 3.11 to 3.13.

### Fixed
- GitHub primary and secondary rate limits (HTTP 403) now defer the project instead of retrying every tick.
- A completed agent turn whose JSON is wrapped in prose is used rather than discarded. A missing final response is reported as such for every adapter instead of surfacing as `StopIteration`.
- Malformed edits, non-UTF-8 source files, agent timeouts and verification timeouts produce specific reasons.
- Git failures include git's own error line, with URL credentials masked.
- A persistent discovery error is recorded once instead of on every tick, and a failing tick no longer stops `serve`.
- `doctor` checks everything, prints one `ok`/`FAIL` line per item and exits nonzero on problems.
- Commits and reviews are titled `Fix #N: <issue title>`, and the User-Agent reports the actual version.

## 0.2.0

Named routes and fallbacks, consultation ladders, opt-in automatic merging and recovery hardening. See [docs/compatibility.md](docs/compatibility.md).

## 0.1.0

First public release: durable dispatch with Codex CLI, Claude Code, OpenCode and OpenClaw on GitHub and GitLab.
