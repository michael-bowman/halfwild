# HalfWild

[![CI](https://github.com/michael-bowman/halfwild/actions/workflows/ci.yml/badge.svg)](https://github.com/michael-bowman/halfwild/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

HalfWild consumes issues from GitHub, GitLab or Gitea (including Forgejo and Codeberg) and dispatches them to coding agents while keeping track of each issue's turns, dependencies, holds and timed waits, which agent, model and login it runs on, and when each login's usage limit resets. It keeps a clone and checkpoint for each issue. If a subscription runs out, another permitted worker can pick up the same work. SQLite records the assignment and progress across restarts.

For example, Claude Code can work on a GitHub client while Codex CLI works on a GitLab service. HalfWild is the traffic coordinator: it decides what runs where and when. The agent does the work, with whatever tools and access its operator gave it, and closes the issue when it is done. Independent issues proceed while another waits on a dependency, a person or a usage limit.

## Why HalfWild

- **Subscription agents as workers.** Coding-agent subscriptions provide far more usage than metered API keys, but they only work through each vendor's own CLI. HalfWild drives those CLIs headlessly, so Claude Code, Codex CLI, OpenCode, OpenClaw and Antigravity CLI can all work the same backlog.
- **Durable work, disposable context.** Every reservation and agent turn is recorded in SQLite. A controller restart, a killed terminal or a reset conversation loses no work and never repeats a turn that may already have been accepted.
- **Dispatch only.** HalfWild never inspects, tests, restricts or publishes an agent's work. The author of an issue decides what it asks for, the agent decides how to do it, and the tracker says when it is finished.

## How it works

```mermaid
flowchart LR
    T[(GitHub / GitLab / Gitea issues)] -- "labelled halfwild" --> C["Controller<br/>SQLite state, slots, routes"]
    C -- "reserve run, pin route" --> W["Detached worker"]
    W -- "issue, its own clone on halfwild/N,<br/>resumed conversation" --> A["Agent CLI<br/>Codex · Claude Code · OpenCode<br/>OpenClaw · Antigravity"]
    A -- "does the work: commits, pushes,<br/>reviews, closes the issue" --> T
    A -- "halfwild report: done, continue,<br/>blocked or depends on #N" --> W
    W --> C
    C -. "optional advice" .-> K["Consultant route"]
```

Each issue gets its own persistent clone on branch `halfwild/N`, and each turn resumes the agent's previous conversation, so uncommitted work and context carry over. Each issue also gets its own temporary directory, `tmp/PROJECT/N` under the state root (mode 0700), set as `TMPDIR`, `TMP` and `TEMP` for the agent; it is kept between turns and removed `tmp_retention_hours` (default 24) after HalfWild sees the issue closed on the tracker, and the clone after `workspace_retention_days` (default 7). `tmp_cleanup = false` keeps temporary directories, and `tmp_cleanup = "report"` only logs what would be removed. The assignment states the turn's deadline; near it HalfWild asks the agent to checkpoint, and at it the turn is stopped and resumed later. Anything the agent left running is stopped when the turn ends. The agent reports where things stand with `halfwild report` (or a JSON object at the end of its final message), which is the only thing HalfWild reads:

| Status | HalfWild's response |
|---|---|
| `halfwild report --status done` | Waits for the tracker. The issue is complete when it is closed. |
| `--status continue --checkpoint "..."` | Queues another turn with the checkpoint, up to `max_turns` in a row. |
| `--status continue --not-before 2026-12-04T00:35Z --reason "..."` | A timed wait for real time to pass (a billing window, propagation, a scheduled event). Releases the slot without notifying anyone and resumes the issue on its own at that time (ISO-8601 UTC or `+48h`, at most 30 days ahead). |
| `--status blocked --reason "..."` | Holds the issue until someone comments on it or runs `halfwild requeue`. |
| `--depends-on 17` | Waits until issue #17 is closed, then resumes. |
| `--consult "..." --tried "..." --observed "..."` | Asks the project's consultant route, then resumes with the advice. |

New comments or description edits wake a held or handed-off issue for another turn, so answering an agent's question on the issue is enough.

| Adapter | CLI | Typical login |
|---|---|---|
| `codex` | Codex CLI (`codex exec`) | ChatGPT subscription |
| `claude` | Claude Code (`claude -p`) | Claude subscription |
| `opencode` | OpenCode (`opencode run --standalone`) | Provider OAuth or API key |
| `openclaw` | OpenClaw embedded agent | OpenAI OAuth or native Claude route |
| `antigravity` | Antigravity CLI (`agy -p`) | Google AI subscription |

## Install and try a restart

On Linux with Git and Python 3.11 or later installed, run

```sh
git clone --branch v0.16.0 --depth 1 https://github.com/michael-bowman/halfwild.git
cd halfwild
./install.sh
export PATH="$HOME/.local/bin:$PATH"
halfwild demo
```

The core uses the Python standard library. Optional frozen computations require Bubblewrap. `pipx install .` or `pip install .` from the checkout also provides the `halfwild` command.

The demo starts a worker, kills the dispatcher after the worker accepts the job and restarts the dispatcher on its saved state. A final `PASS` confirms that the original worker finished and the issue was handed off exactly once. It runs without accounts or model credentials.

## Connect projects

Install and sign in to the agent CLIs you intend to use; [the adapter guide](docs/adapters.md) covers each CLI, login profiles and permissions. Start a single repository with [examples/config.toml](examples/config.toml) or copy the complete [two-project configuration](examples/backlog.toml):

```sh
install -Dm600 examples/backlog.toml ~/.config/halfwild/config.toml
```

Set `tracker` to `github`, `gitlab` or `gitea`. GitHub and GitLab default to github.com and gitlab.com; `host` points either at a self-hosted server. Gitea has no default host, and the same kind covers Forgejo, which speaks the same API:

```toml
[projects.site]
tracker = "gitea"            # Gitea or Forgejo
host = "codeberg.org"        # required for Gitea
repo = "your-org/your-repo"
token_env = "HALFWILD_GITEA_TOKEN"
label = "halfwild"
```

HalfWild's own token only needs to read issues and clone; give it as an environment variable (`token_env`) or a command such as a secret-manager lookup (`token_command`). Either way it is removed from the agents' environment. Agents run in your environment as you, so give each one the permissions and credentials its work needs through its own configuration or the `args` setting. Run `halfwild doctor` to check connections and CLIs, then `halfwild serve`. `halfwild status --table` summarizes every tracked issue, and `halfwild pause PROJECT --reason "..."` stops new turns for a project until `halfwild resume PROJECT`. Set `notify` to a command (such as the [Telegram example](examples/notify-telegram.sh)) or `notify_url` to a webhook to hear about held issues, uncertain runs and login holds. A [systemd user unit](examples/halfwild.service) is included.

A project's `instructions` setting adds one line to every assignment pointing the agent at the project's own rules. `instructions = "/srv/team/agents.md"` names a file on the host as-is. `instructions = "repo:docs/DIRECTION.md"` names a file relative to the root of the issue's repository checkout, so the rules can live and change with the code; the assignment then reads "Before starting, read the project instructions in your repository checkout: docs/DIRECTION.md". A `repo:` path must be relative, without a leading `/` or `..` segments. HalfWild only mentions the file; it never reads, fetches or checks it.

Label an issue `halfwild`. A lower numeric priority such as `priority:1` (or the GitLab scoped form `priority::1`) runs first; with several priority labels the lowest number wins. Use `Depends on: #17` to wait for another issue in the same repository, `reasoning:high` to change the reasoning level for one issue and `halfwild:blocked` to hold it.

### Independent work in the same project

The default is one worker per project. For projects using
`staged_dispatch = true`, follow [staged dispatch](docs/staged-dispatch.md)
for release turns, measurements, lanes and optional frozen computation.
The rules below describe the default scheduler.

Set `max_workers = 3` (range 1–3) in a
project's table and add `halfwild:parallel` alongside the normal selection
label on each independent issue. Only tagged turns can overlap each other.
All turns still count against global `slots`. Among eligible workers,
projects with fewer active runs go first, then priority and issue number.

Good candidates include fixture tests and independent experiments. Give each
worker separate inputs, outputs, ports and temporary resources. Each issue
already has its own clone, branch and temporary directory. Leave merges,
deployments, migrations and shared infrastructure work untagged. An untagged
worker runs alone within its project. Use cross-project coordination separately
if two repositories share a deployment target.

To integrate a parallel change, remove the parallel label and report
`--status continue` with a checkpoint. Wait for the exclusive turn before
rebasing, checking the new head and merging. Label and limit changes affect
future turns only. The dispatcher controls admission. It relies on workers to
respect these instructions and cannot intercept commands they run.

### Per-issue execution limits

For a long investigation, combine `profile:deep` (an enabled profile) with any of these labels.
Leave a label off to keep the normal project and profile settings. A running worker
keeps its assignment. Changes apply at the next admission.

| Label | Effect |
|---|---|
| `halfwild:timeout:8h` | Give each worker turn up to eight hours, including any retry after a failed resume. |
| `halfwild:turns:3` | Allow three worker turns in total, including turns ending in a wait or a request for advice. Without this label, `max_turns` still limits consecutive turns. |
| `halfwild:runtime:24h` | Cap total active worker time for this issue. Queuing, repository preparation, timed waits and consultant time are excluded. The last turn can be shorter. |
| `halfwild:warning:15m` | Ask for a checkpoint fifteen minutes before the deadline. The normal lead is the smaller of five minutes and 10% of the turn. A shortened turn that cannot fit the lead uses 10% of the remaining time. |
| `halfwild:fallback:off` | Wait for the selected profile when unavailable or below a usage threshold. Use `on` or remove the label to restore configured fallback rules. |

Use one label per setting, 1–50 turns, and positive whole durations up to 30 days
with a single lowercase unit (`s`, `m`, `h` or `d`). The warning must be shorter
than the configured turn timeout. Invalid values, conflicting selections and a
reasoning override that would downgrade a persistent profile leave the issue
waiting with a reason. Choose the persistent profile on its own. No label grants
access to another login, bypasses a hold or changes parallel admission.

HalfWild measures worker launches from version 0.14 onward, even before a cap
is added. A rejected launch uses its elapsed time and leaves the turn count
unchanged. An unresolved launch reserves its time slice. Restarting, waiting,
reopening or requeuing preserves this history. Raise or remove an exhausted
label to allow more work. A completed issue still needs to close on the tracker.

`halfwild status --table` shows the effective timeout, unstarted turns, live time
left, remaining active time when capped, warning lead and any fallback opt-out.
Use `halfwild explain PROJECT ISSUE` for the deadline, seconds and resolved policy.

## Routes and advice

A profile names an adapter, exact model and login. For example, the two-project configuration includes these settings:

```toml
[profiles.patch]
adapter = "codex"
model = "gpt-5.6-luna"
auth = "coding-subscription"
fallbacks = ["second"]

[profiles.second]
adapter = "claude"
model = "claude-haiku-5-5"
auth = "consulting-subscription"
```

An issue label such as `profile:patch` takes precedence over the project and dispatcher defaults; changing it on an idle issue moves the issue to that route with a fresh conversation. A profile may set `reasoning` (`low`, `medium`, `high` or `xhigh`; Codex also accepts `max`, `ultra` and `persistent`) and override its adapter's `timeout`; without `reasoning` each CLI uses its own default. Each project lists the profiles it permits. A route can step aside before its allowance runs out (see [early fallback](#early-fallback)).

### When a subscription runs out

A provider usage rejection holds the affected model or login until its reset.
The rejection consumes no worker turn. New work can use the next configured
fallback immediately. For work already in progress, the next eligible turn
depends on how long the wait would be.

- **30 minutes or less.** Wait and resume the same conversation. A missing reset
  time uses the usual five-minute retry.
- **More than 30 minutes.** Try the issue's permitted subscription routes in
  order. Skip profiles sharing an exhausted login. With no available alternative,
  retain the conversation and wait. Use `halfwild:fallback:off` to require the
  selected profile.

A switch starts a fresh conversation with the existing checkout, checkpoint
and remaining limits. The new route stays assigned when the original recovers.
Keep enough detail in each checkpoint for another agent to continue. A running
or uncertain turn is never replaced. Timed waits and dependencies still apply.
See [recovery](docs/recovery.md#routing-and-consultation) for details.

### Early fallback

HalfWild can move work off a subscription while some allowance is still left, instead of waiting for the provider to refuse a turn. Give the login a local usage source and give the profiles that should step aside a threshold:

```toml
[auth_profiles.coding-subscription.usage]
source = "codex"            # Codex CLI's own rate-limit records in its session logs (~/.codex/sessions)
label = "ChatGPT"           # name used in reasons
max_age_hours = 12          # older readings count as unknown

[profiles.patch]
# ...
min_remaining_percent = 15        # windows longer than 24 hours (weekly)
min_remaining_percent_short = 10  # windows of 24 hours or less (5-hour); defaults to min_remaining_percent
```

While a window has less left than its threshold, route selection skips that profile like a held one and tries its fallbacks; `halfwild status --table` shows why (`fallback: patch: ChatGPT weekly allowance 8% left (< 15%)`), and if every candidate is low or held the issue waits with each reason. Thresholds can also be set on the `usage` table to apply to every profile on that login; a profile's own value wins, and `0` turns it off. Nothing changes unless a threshold is set.

- `source = "codex"` reads the newest `rate_limits` record (five-hour and weekly windows) from the tails of the most recently written Codex session logs under `homes` (default `PROFILE/.codex`, or the agent's `CODEX_HOME`). It opens no login file and calls nothing; any Codex run on the account, interactive or not, refreshes it. A window whose reset time has passed since the reading counts as unused.
- `source = "command"` runs `command` (at most every `refresh_seconds`, default 300, with `timeout`, default 60) and reads JSON such as `{"read_at": 1797126000, "windows": [{"window": "weekly", "remaining_percent": 42, "resets_at": 1797650000}]}`. `window` may be `5h`, `weekly`, `daily`, `90m`, `7d` or a number of minutes; `used_percent` may be given instead of `remaining_percent`. Use it for CLIs whose usage HalfWild cannot read from a file (for example a wrapper around `claude -p /usage` or `agy usage --json`).
- A missing, unreadable or stale reading never holds a route back; HalfWild logs it once. When the allowance recovers, the next selection uses the primary route again.
- New work and idle issues without a conversation pick their route at each admission. An issue whose conversation is already on a route keeps it through a short-window dip; when a long (weekly) window is under the threshold it moves at its next turn to the route selection would choose now, with a fresh conversation, and the move is logged. If nothing better is available it carries on until the provider refuses. A running turn is never interrupted.

`halfwild usage` prints each login's reading and which route every enabled profile of a project would get now; `halfwild usage --assume chatgpt:weekly=8` shows what would happen at 8% without changing anything. `halfwild doctor` shows the readings too.

Consultation is optional. The service example sets `consultants = ["second", "patch"]`. A worker can ask for advice with its question, what it tried and what it observed, and follow up with the same consultant. HalfWild saves the discussion with the issue and returns the advice on the worker's next turn. `max_consultations` (default 3) and `consultation_exchanges` (default 3) bound it per issue. A waiting issue releases its slot. A consultant profile can replace its agent's `args` or drop variables with `unset_env`, so it can run without the worker's push credentials ([per-profile overrides](docs/adapters.md#per-profile-overrides)).

`halfwild status` shows active work and waits. `halfwild explain service 17` includes the chosen route and every run. See the [recovery guide](docs/recovery.md) for uncertain outcomes and operator commands.

## Verification

Run `python3 -m unittest discover -s tests -v` for the model-free suite. The [release matrix](docs/release-matrix.md) lists acceptance cases and the [compatibility report](docs/compatibility.md) records live results by version.

[MIT License](LICENSE)
