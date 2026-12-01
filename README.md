# HalfWild

[![CI](https://github.com/michael-bowman/halfwild/actions/workflows/ci.yml/badge.svg)](https://github.com/michael-bowman/halfwild/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

HalfWild manages a backlog of coding issues across GitHub and GitLab. Give each project a coding agent, a test command and a merge policy. The Linux dispatcher selects issues, runs the agents, verifies their changes and links each fix to its issue. State lives in embedded SQLite. There is no database server to install.

For example, Claude Code can work on a GitHub client while Codex CLI works on a GitLab service. The client opens a pull request for human review. The service can merge a verified change automatically, confirm that it reached the target branch, close its issue and start the next dependent fix from the updated code. Independent issues can proceed while a review or dependency is outstanding.

## Why HalfWild

- **Subscription agents as workers.** Coding-agent subscriptions provide far more usage than metered API keys, but they only work through each vendor's own CLI. HalfWild drives those CLIs headlessly, so Claude Code, Codex CLI, OpenCode, OpenClaw and Antigravity CLI can all work the same backlog.
- **Durable work, disposable context.** Every reservation, model turn, verification and tracker write is recorded in SQLite with its own receipt. A controller restart, a killed terminal or a reset conversation loses no work and never repeats a model turn that may already have been accepted.
- **A hard boundary between dispatch and project work.** Agents only propose edits. The dispatcher applies them, runs the project's tests in a network-less sandbox, and alone holds tracker credentials for branches, reviews, merges and comments.

## How it works

```mermaid
flowchart LR
    T[(GitHub / GitLab issues)] -- "labelled halfwild" --> C["Controller<br/>SQLite state, slots, routes"]
    C -- "reserve run, pin route" --> W["Detached worker"]
    W -- "issue + source context" --> A["Agent CLI in bubblewrap<br/>Codex · Claude Code · OpenCode<br/>OpenClaw · Antigravity"]
    A -- "JSON edits, dependency or question" --> W
    W -- "apply edits, run tests offline" --> V["Verified commit"]
    V --> C
    C -- "branch, review, note, merge (receipted)" --> T
    C -. "optional advice" .-> K["Consultant route"]
```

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
git clone --branch v0.3.1 --depth 1 https://github.com/michael-bowman/halfwild.git
cd halfwild
./install.sh
export PATH="$HOME/.local/bin:$PATH"
halfwild demo
```

HalfWild has no third-party dependencies. `pipx install .` or `pip install .` from the checkout also provides the `halfwild` command.

The demo starts a worker, kills the dispatcher after the worker accepts the job and restarts the dispatcher on its saved state. A final `PASS` confirms one worker and one simulated review. It runs without accounts or model credentials.

## Connect projects

Install bubblewrap and the agent CLIs you intend to use. [The adapter guide](docs/adapters.md) covers private login profiles and executable mounts for Codex CLI, Claude Code, OpenCode, OpenClaw and Antigravity CLI. Start a single repository with [examples/config.toml](examples/config.toml) or copy the complete [two-project configuration](examples/backlog.toml):

```sh
install -Dm600 examples/backlog.toml ~/.config/halfwild/config.toml
```

Set the two repository names, token environment variables, executable locations, test commands and model names for your accounts. In the example, the GitLab project requires a passing CI job named `verify`. Run `halfwild doctor` to check connections and CLIs, then `halfwild serve`. `halfwild status --table` summarizes every tracked issue. A [systemd user unit](examples/halfwild.service) is included.

Label a small issue `halfwild`. The dispatcher can propose edits to existing files matched by the project's editable paths. A lower numeric priority such as `priority:1` runs first. Use `Depends on: #17` to wait for another issue in the same repository.

## Routes, advice and reviews

A profile names an adapter, exact model and operator-provisioned login. For example, the two-project configuration includes these settings:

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

An issue label such as `profile:patch` takes precedence over the project and dispatcher defaults. Each project lists the profiles it permits. An explicitly rejected model can fall back to the next permitted route. When acceptance is uncertain, HalfWild retains the original execution for reconciliation. Subscription profiles use dedicated logins. A fallback to a profile declared as billable API authentication requires an additional operator setting.

Consultation is optional. The service example sets `consultants = ["second", "patch"]`. A worker can ask for advice with the code it saw, the attempted fix and its observed result. HalfWild saves the discussion with the issue. If the first answer fails, the next consultant sees that answer and the new evidence. A waiting issue releases its coding slot.

Review-only is the default. On an explicitly enabled project, automatic merge checks the verified revision and the tracker's merge conditions. `halfwild status` shows active work and waits. `halfwild explain service 17` includes the chosen route, original runs and publication receipts. See the [recovery guide](docs/recovery.md) for uncertain outcomes and operator commands.

## Verification

Run `python3 -m unittest discover -s tests -v` for the model-free suite. The [release matrix](docs/release-matrix.md) lists acceptance cases and the [compatibility report](docs/compatibility.md) records live results by version. Agent CLIs and model availability depend on the operator's account.

[MIT License](LICENSE)
