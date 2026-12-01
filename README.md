# HalfWild

[![CI](https://github.com/michael-bowman/halfwild/actions/workflows/ci.yml/badge.svg)](https://github.com/michael-bowman/halfwild/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

HalfWild dispatches a backlog of issues across GitHub and GitLab to coding agents. Give each project a coding agent and the issues to work. The Linux dispatcher selects issues, respects their dependencies, hands each one to an agent and watches the tracker until the issue is closed. State lives in embedded SQLite. There is no database server to install.

For example, Claude Code can work on a GitHub client while Codex CLI works on a GitLab service. HalfWild is the traffic coordinator: it decides what runs where and when. The agent does the work, with whatever tools and access its operator gave it, and closes the issue when it is done. Independent issues proceed while another waits on a dependency, a person or a usage limit.

## Why HalfWild

- **Subscription agents as workers.** Coding-agent subscriptions provide far more usage than metered API keys, but they only work through each vendor's own CLI. HalfWild drives those CLIs headlessly, so Claude Code, Codex CLI, OpenCode, OpenClaw and Antigravity CLI can all work the same backlog.
- **Durable work, disposable context.** Every reservation and agent turn is recorded in SQLite. A controller restart, a killed terminal or a reset conversation loses no work and never repeats a turn that may already have been accepted.
- **Dispatch only.** HalfWild never inspects, tests, restricts or publishes an agent's work. The author of an issue decides what it asks for, the agent decides how to do it, and the tracker says when it is finished.

## How it works

```mermaid
flowchart LR
    T[(GitHub / GitLab issues)] -- "labelled halfwild" --> C["Controller<br/>SQLite state, slots, routes"]
    C -- "reserve run, pin route" --> W["Detached worker"]
    W -- "issue + fresh clone on halfwild/N" --> A["Agent CLI<br/>Codex · Claude Code · OpenCode<br/>OpenClaw · Antigravity"]
    A -- "does the work: commits, pushes,<br/>reviews, closes the issue" --> T
    A -- "status: done, continue,<br/>blocked or depends on #N" --> W
    W --> C
    C -. "optional advice" .-> K["Consultant route"]
```

Each turn, the agent gets the issue text, a fresh clone of the repository on branch `halfwild/N` (continuing that branch if it already exists) and any checkpoint from its previous turn. It ends its final message with a small status object, which is the only thing HalfWild reads:

| Status | HalfWild's response |
|---|---|
| `{"status":"done"}` | Waits for the tracker. The issue is complete when it is closed. |
| `{"status":"continue","checkpoint":"..."}` | Queues another turn with the checkpoint, up to `max_turns` in a row. |
| `{"status":"blocked","reason":"..."}` | Holds the issue for its owner until `halfwild requeue`. |
| `{"depends_on":[17]}` | Waits until issue #17 is closed, then resumes. |
| `{"consult":{...}}` | Asks the project's consultant route, then resumes with the advice. |

| Adapter | CLI | Typical login |
|---|---|---|
| `codex` | Codex CLI (`codex exec`) | ChatGPT subscription |
| `claude` | Claude Code (`claude -p`) | Claude subscription |
| `opencode` | OpenCode (`opencode run --standalone`) | Provider OAuth or API key |
| `openclaw` | OpenClaw embedded agent | OpenAI OAuth or native Claude route |
| `antigravity` | Antigravity CLI (`agy -p -`) | Google AI subscription |

## Install and try a restart

On Linux with Git and Python 3.11 or later installed, run

```sh
git clone --branch v0.4.0 --depth 1 https://github.com/michael-bowman/halfwild.git
cd halfwild
./install.sh
export PATH="$HOME/.local/bin:$PATH"
halfwild demo
```

HalfWild has no third-party dependencies. `pipx install .` or `pip install .` from the checkout also provides the `halfwild` command.

The demo starts a worker, kills the dispatcher after the worker accepts the job and restarts the dispatcher on its saved state. A final `PASS` confirms that the original worker finished and the issue was handed off exactly once. It runs without accounts or model credentials.

## Connect projects

Install the agent CLIs you intend to use and sign them in. [The adapter guide](docs/adapters.md) covers each CLI, login profiles and permissions. Start a single repository with [examples/config.toml](examples/config.toml) or copy the complete [two-project configuration](examples/backlog.toml):

```sh
install -Dm600 examples/backlog.toml ~/.config/halfwild/config.toml
```

Set the repository names, token environment variables and model names for your accounts. HalfWild's own token only needs to read issues and clone. Agents run in your environment as you, so give each one the permissions and credentials its work needs through its own configuration or the `args` setting. Run `halfwild doctor` to check connections and CLIs, then `halfwild serve`. `halfwild status --table` summarizes every tracked issue. A [systemd user unit](examples/halfwild.service) is included.

Label an issue `halfwild`. A lower numeric priority such as `priority:1` runs first. Use `Depends on: #17` to wait for another issue in the same repository.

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

An issue label such as `profile:patch` takes precedence over the project and dispatcher defaults. Each project lists the profiles it permits. An explicitly rejected model or an exhausted subscription can fall back to the next permitted route, and other work continues. When acceptance is uncertain, HalfWild retains the original execution for reconciliation instead of starting a second one. A fallback to a profile declared as billable API authentication requires an additional operator setting.

Consultation is optional. The service example sets `consultants = ["second", "patch"]`. A worker can ask for advice with its question, what it tried and what it observed. HalfWild saves the discussion with the issue and returns the advice on the worker's next turn. A waiting issue releases its slot.

`halfwild status` shows active work and waits. `halfwild explain service 17` includes the chosen route and every run. See the [recovery guide](docs/recovery.md) for uncertain outcomes and operator commands.

## Verification

Run `python3 -m unittest discover -s tests -v` for the model-free suite. The [release matrix](docs/release-matrix.md) lists acceptance cases and the [compatibility report](docs/compatibility.md) records live results by version. Agent CLIs and model availability depend on the operator's account.

[MIT License](LICENSE)
