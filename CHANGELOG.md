# Changelog

## 0.16.0

- Opt projects into [staged dispatch](docs/staged-dispatch.md) with lane preferences, aging and alternating integration and parallel work.
- Keep explicitly marked measurement waits asleep through routine comments. Preserve operator requeue and replies on blocked issues.
- Allow a pinned, offline Bubblewrap computation during a routine release. Coding agents, migrations and uncertain runs retain exclusive boundaries.
- Record ready times and reservations in an additive table. No destructive migration or new service.

## 0.15.0

### Changed
- Resume idle work on another permitted subscription if a confirmed usage limit has more than 30 minutes left. Keep the workspace, checkpoint, turns and runtime accounting. Short waits preserve the conversation.
- Commit automatic handoffs when a slot is reserved. Show a scheduled wait ahead of a provider hold. Existing configuration and schema 8 still work.

## 0.14.0

### Added
- Set per-issue worker timeouts, total turns, cumulative active time, warning lead and fallback preference with tracker labels. Untagged work keeps the project and profile defaults.
- See the effective limits, remaining turns and remaining time in status and worker assignments.

### Fixed
- Failed session resumes share the original deadline. Long CLI logs retain the initial session and final report. Checkpoint handoffs preserve the full text, including through waits and consultations.

### Upgrade
- Schema 8 backs up existing state and adds a worker clock. Accounting starts with the first worker launched on this version. See [recovery](docs/recovery.md) before downgrading.

## 0.13.0

### Added
- Opt in to concurrent independent work with the `halfwild:parallel` issue label and a project `max_workers` setting of 2 or 3. The default stays at one. Untagged turns run exclusively within their project. Projects with fewer active workers get first claim on free slots.
- Worker assignments explain how to return to exclusive integration. Status and doctor show project capacity.

### Upgrade
- Schema 7 backs up existing state and moves project admission into the reservation transaction. See [recovery](docs/recovery.md) for rollback instructions.

## 0.12.0

### Added
- Early fallback: a profile can leave its route *before* its subscription runs out. An auth profile's `usage` table names a local usage source (`source = "codex"` reads the rate-limit records Codex CLI writes into its session logs; `source = "command"` runs an operator command that prints JSON), and `min_remaining_percent` (windows longer than 24 hours, such as weekly) and `min_remaining_percent_short` (24 hours or less, such as five hours) set the thresholds, on the profile or for every profile on the login. While a window is under its threshold, route selection skips the route like a held one and tries its fallbacks, for workers and consultants alike, within the project's `enabled_profiles`; when every candidate is low or held the issue waits with each reason. Off unless a threshold is set.
- Missing, unreadable or stale readings (older than `max_age_hours`, default 6) never hold a route back and are logged once; recovery above the threshold returns new work to the primary route automatically.
- An idle issue whose conversation is on a route whose login is under its *long-window* threshold moves to the currently selected route at its next turn, with a fresh conversation and a logged event. Short-window dips do not move a conversation, nothing moves when no better route is available, and a running turn is never interrupted.
- `halfwild status --table` shows why an issue runs on a fallback (`fallback: astra: ChatGPT weekly allowance 8% left (< 15%)`).
- `halfwild usage [--project NAME] [--assume AUTH:WINDOW=PERCENT]` prints each login's reading and the route each enabled profile would get now, or under an assumed reading, without changing anything. `halfwild doctor` lists the readings.

## 0.11.0

### Changed
- A closed issue's temporary directory (`tmp/PROJECT/N`) is now removed `tmp_retention_hours` after HalfWild first sees the issue closed on the tracker (default 24; `0` removes it at once as 0.8.2 to 0.10.0 did), so an agent's leftovers can still be inspected for a day. It can be set globally or per project. Issues that are running, queued, waiting, held, handed off, cancelled or draining keep their directory, as before, and nothing is removed while a run for the issue is live. A reopened issue keeps or recreates its directory.
- Each removal is recorded as an event and printed to standard error (the service log) with the path and the space freed; a directory that cannot be removed is reported once and retried on later ticks instead of being skipped silently.
- Removal refuses any path that is not a plain directory exactly two levels under the tmp root; symlinks are still unlinked, never followed.

### Added
- `tmp_cleanup = false` turns temporary-directory removal off; `tmp_cleanup = "report"` logs what would be removed and its size without deleting anything.
- Empty `tmp/PROJECT` directories of projects with no unfinished issue are removed.
- `halfwild doctor` lists closed issues whose temporary directories are waiting for removal separately from orphans.

## 0.10.0

### Added
- Expanded Codex reasoning levels: the `codex` adapter now accepts `max`, `ultra` and `persistent` in addition to `low`, `medium`, `high` and `xhigh`, across profile/agent configuration, `reasoning:LEVEL` issue labels and `codex exec` / `codex exec resume` (`-c model_reasoning_effort="..."`). Other adapters (`claude`, `opencode`, `antigravity`, `openclaw`) still reject unsupported reasoning levels, and configuration validation now enforces each adapter's supported levels.
- Per-profile `timeout` override: `[profiles.<name>]` accepts an optional positive numeric `timeout` (in seconds) that overrides `[agents.<kind>].timeout` (default `3600`) for that profile's turn deadline and stop warning without affecting other profiles on the same adapter. Invalid `timeout` values (zero, negative, non-numeric, boolean, NaN/Inf) are rejected when the configuration loads.

### Documentation
- Documented the Codex `max`, `ultra` and `persistent` reasoning levels and the per-profile `timeout` override in the README, adapter guide and example configuration.

## 0.9.0

### Added
- Gitea tracker, which also covers Forgejo (and so Codeberg): `tracker = "gitea"` with a required `host`, since there is no default server. HalfWild reads `https://HOST/api/v1/repos/OWNER/REPO` with `Authorization: token ...`, pages issues 50 at a time (Gitea's default `MAX_RESPONSE_ITEMS`) with `limit`, asks for `type=issues` and still skips any row with a `pull_request`, checks closure on the issue itself and reads activity from issue comments with `since`. Label selection, `priority:N`, `halfwild:blocked`, `Depends on: #N`, `profile:NAME` and the rate-limit, no-redirect and token refresh handling work as on GitHub and GitLab. Tokens come from `token_env` or `token_command` as before. The identity of a Gitea project is `gitea@HOST`.
- The workspace clone honours `SSL_CERT_FILE`, `SSL_CERT_DIR`, `GIT_SSL_CAINFO` and `GIT_SSL_CAPATH` from HalfWild's environment, so a self-hosted tracker with a private certificate authority works for the clone as it already did for the tracker client. No other variables reach the clone.

### Documentation
- README tracker list and a Gitea configuration example; the adapter guide describes the Gitea API and how agents push, open and merge pull requests, comment and close issues with `tea` or the API while keeping the token off command lines; the example configuration and release matrix mention Gitea. The compatibility report records a live end-to-end run against Gitea 28.4.0.

## 0.8.3

### Fixed
- The Antigravity CLI adapter now delivers the assignment. `agy` takes its prompt only as the `-p` argument and does not read standard input, so `agy -p -` with the request on stdin sent a literal `-`: the model answered "How can I help?" and never saw the issue. The prompt now tells the agent to read the turn's `request.txt`, like the OpenCode adapter, which keeps the assignment out of the command line and its size limits. Found with Antigravity CLI 1.5.24 before routing any issue to it; the 1.5.20 check in v0.3.0 had only confirmed that the CLI acknowledged a turn.
- `--disable-slash-commands` is passed to `agy`, as the 0.3.0 notes already said.
- A Google AI plan limit no longer uses up an issue's turns. `RESOURCE_EXHAUSTED`, "You have exhausted your quota on this model", "You have exhausted your capacity on this model" and "individual quota reached" end the run as `rejected` without counting a turn and hold the login until the reset the error states ("Your quota will reset after 1h2m3s", a `retryDelay`, or an ISO-8601 time), else for five minutes, the same handling Claude Code limits got in 0.8.1.

### Changed
- `native-route.json` records the model `agy` reports in its `init` event.

### Documentation
- The adapter guide gives an Antigravity profile example, how a region rejection on IPv6 can be avoided (IPv4 preference and `GODEBUG=netdns=cgo`) and how Google AI plan limits are handled. The compatibility report records a live Antigravity CLI 1.5.24 run.

## 0.8.2

### Added
- A temporary directory per issue. Each turn creates `tmp/PROJECT/N` under the state root (mode 0700) and sets `TMPDIR`, `TMP` and `TEMP` to it for every adapter. It is kept between turns, so a resumed conversation still finds its files, and through held, waiting and queued periods. It is removed once the issue is done (closed on the tracker) and no run for it is live, in the same tick that retires workspaces; the clone itself still follows `workspace_retention_days`. Removal never leaves the `tmp` directory and never follows a symlink. Workers had been leaving virtualenvs, database directories, image tarballs and screenshots in a small tmpfs `/tmp`, which filled its quota and broke tools on the host.
- The assignment asks agents to use `$TMPDIR` for temporary files, never hard-coded `/tmp` paths.
- `halfwild doctor` reports the size of the temporary directories and lists orphaned ones (issues no longer tracked, or done but not yet removed).

## 0.8.1

### Fixed
- A provider usage limit no longer uses up an issue's turns. Claude Code reports a Claude subscription limit as a structured error (`"api_error": "usage_limit_reached"` with `rate_limit_info.resetsAt`, also sent in a `rate_limit_event`) and wording such as "You've hit your 5-hour limit · resets 6:20pm (UTC)". HalfWild read neither, so the CLI's exit was treated as an ordinary failed turn and queued again at once, until `max_turns` held the issue. It now recognises the structured error and any "hit your … limit" wording, ends the run as `rejected` without counting a turn, holds the login until `resetsAt` (or a reset time stated in UTC, else five minutes), and moves issues that have not started to the route's fallback. An issue whose conversation is already on the held route waits for the reset and then resumes. Found when five issues on one deployment were held within minutes of each other.
- `explain` and `status` show a held route's reset time as ISO-8601 UTC instead of a Unix epoch.

### Documentation
- The README opens with what HalfWild keeps track of, says how usage limits interact with fallbacks and pinned routes, and gives `pause` its required `--reason`. The recovery guide describes the usage-limit handling.

## 0.8.0

### Added
- Repository-relative project instructions. `instructions = "repo:docs/DIRECTION.md"` tells the agent to read that file relative to the root of its own repository checkout ("Before starting, read the project instructions in your repository checkout: docs/DIRECTION.md"), so a project's rules can be versioned with its code instead of living on the dispatcher host. HalfWild only mentions the path and never reads, fetches or checks the file. The path must be relative, without a leading `/` or `..` segments; anything else is rejected when the configuration loads. Absolute paths work as before.
- Priority labels in GitLab's scoped form, `priority::N`, mean the same as `priority:N`. If an issue carries several priority labels in either form, the lowest number (the most urgent) counts.

## 0.7.1

### Fixed
- `halfwild requeue`, `wait` and `reroute` now work while the controller is running. They are single database transactions, so SQLite serializes them against a tick; before, they failed with a lock error unless the controller was stopped. Errors are reported in one line instead of a traceback. `resolve` still expects the controller to be stopped. Found while converting a live agent's homemade wake timer into a timed wait.

## 0.7.0

### Added
- Timed waits. `halfwild report --status continue --not-before TIME --reason "..."` (ISO-8601 UTC or `+48h`, up to 30 days ahead; JSON fallback key `not_before`) parks an issue in `waiting` until that time without holding it or notifying anyone, then resumes it on its own with its checkpoint and conversation. New issue activity still wakes it early, the hold label still wins, and `requeue` ends it immediately. Agents previously had to report `blocked` (which notifies people) and arrange their own wake-up for waits on billing windows, propagation or scheduled events. The assignment now tells agents to use it.
- `halfwild wait PROJECT ISSUE --until TIME --reason "..."` lets an operator set the same timed wait on an idle issue.
- `status` and `explain` show `not_before` for timed waits.

### Changed
- Database schema 6 adds `jobs.not_before`; the database is backed up before the migration, as before.

## 0.6.2

### Documentation
- Separate agent logins: keep your own `HOME` and select the login with the CLI's configuration-directory variable (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`) in the agent's or profile's `env`. A separate `HOME` still works but hides the operator's Git setup, credential helpers and other tools from the agent, which is now stated. `exclusive` is described as needed only for CLIs that cannot share one login concurrently.

## 0.6.1

### Fixed
- Claude Code's subscription-limit messages ("Claude AI usage limit reached|…", "You've hit your session limit · resets …") are now recognised as a usage limit, so the route waits or moves to its fallback instead of treating the turn as an unexplained failure. Found while moving a live deployment from Codex to Claude.

## 0.6.0

### Added
- Per-profile overrides: a profile can replace its agent's `args`, add `env` and remove variables with `unset_env`. For example, a consultant can run the same CLI without the worker's push credentials. Invalid values are rejected when the configuration loads.

## 0.5.3

### Fixed
- The Telegram notification example failed with a Python syntax error from its shell quoting, so it never sent anything. It is now covered by a test.

## 0.5.2

### Added
- An existing git worktree placed or symlinked at `workspaces/PROJECT/ISSUE` is adopted as the issue's workspace, so work can move to HalfWild from another dispatcher or a hand-made checkout without losing local files. A symlink that leads nowhere is reported instead of replaced.

## 0.5.1

### Fixed
- An issue the agent closes during its own turn now ends as `done` instead of `cancelled`. Found on the first live run.

## 0.5.0

Everything needed to run HalfWild as a daily driver.

### Added
- Each issue keeps its own persistent clone across turns, removed `workspace_retention_days` (default 7) after the issue is closed. A damaged clone is set aside and re-created from the issue branch.
- Turns resume the agent's previous conversation (Codex threads, Claude Code and OpenClaw sessions, OpenCode sessions, Antigravity conversations). A route change, an unresumable session or `halfwild requeue --fresh` starts a new one.
- Graceful deadlines: the assignment states when the turn ends, a `stop-requested` file appears near the end, and a turn stopped at its deadline is resumed rather than marked uncertain. A CLI error after the turn started is resumed the same way.
- Process custody: the worker is a child subreaper, so everything the agent starts, including detached daemons, is found and stopped when the turn ends. No systemd or privileges needed, so it works in containers.
- `halfwild report` for agents to record their status and checkpoint at any point in a turn. A JSON object at the end of the final message still works.
- First-class `reasoning` (`low`, `medium`, `high`, `xhigh`) and `fast` on profiles and agents, with per-issue `reasoning:LEVEL` and `fast:on` labels. Unsupported combinations wait with a clear reason.
- New comments and description edits wake held and handed-off issues for another turn.
- Notifications through a `notify` command or `notify_url` webhook, once per event, with a Telegram example.
- Consultation follow-ups with the same consultant; `max_consultations` and `consultation_exchanges` per project.
- `token_command` to fetch the tracker token from a secret manager. The token variable is removed from agents' environment unless `share_token = true`.
- `halfwild pause` / `resume PROJECT`, a configurable `hold_label`, an optional per-project `instructions` reference, and an automatic database backup before schema migrations.

### Changed
- Changing an idle issue's `profile:` label moves it to that route with a fresh conversation.
- A CLI that fails before accepting the turn marks the run failed (nothing ran) instead of uncertain.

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
