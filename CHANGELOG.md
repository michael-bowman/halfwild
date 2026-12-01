# Changelog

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
