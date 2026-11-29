# HalfWild

HalfWild turns labeled GitHub or GitLab issues into tested pull requests or merge requests. Run it as a Linux user service, choose a coding agent, and tell it which files the agent may edit and which command must pass. You review and merge the result.

HalfWild is designed for small fixes to existing files. It keeps a durable record of the worker, its proposed changes and the tracker updates, so an interrupted controller can resume work.

## Install and try the restart demo

On Linux with Git and Python 3.11 or later, run:

```sh
git clone --branch v0.1.0 --depth 1 https://github.com/michael-bowman/halfwild.git
cd halfwild
./install.sh
export PATH="$HOME/.local/bin:$PATH"
halfwild demo
```

The demo accepts a simulated issue, kills the controller and starts a replacement. Watch for a final `PASS` reporting one run, the same worker, a verified fix and one simulated review. It uses temporary state and requires no accounts, model calls or credentials.

## Verified agent and tracker combinations

| Agent | GitHub Issues → pull request | GitLab Issues → merge request |
|---|---|---|
| Codex CLI | Passed | Passed |
| Claude Code | Passed | Passed |
| OpenCode (standalone) | Passed | Passed |
| OpenClaw (embedded, native Claude route) | Passed | Passed |

Each live case started with a failing test and finished with one linked review. An independent checkout passed the unchanged test. The tests covered the CLI versions and operating modes in the [compatibility report](docs/compatibility.md).

On both trackers, an OpenClaw worker completed after a controller restart during inference. When the tracker accepted a review or comment but the response was lost, HalfWild recovered the original record. In single-slot tests, blocked issues released capacity and resumed after their dependencies closed. Cancelled and failed jobs preserved their files while eligible work proceeded. If the outcome of a model call remains unknown, the operator can inspect the original run before authorizing another attempt.

## Connect a private repository

1. Install Git, Python 3.11+, bubblewrap and the desired agent CLI. Run `./install.sh`. Add `$HOME/.local/bin` to PATH if needed.
2. From the checkout, run `install -Dm600 examples/config.toml "$HOME/.config/halfwild/config.toml"` to create the configuration directory and install the template. Set the tracker, repository, base branch, agent model, input globs and test command. Editable globs should cover production source; verification files should have separate paths.
3. Set the named tracker token in the **dispatcher environment**. GitHub needs access to the selected private repo, contents, issues and pull requests. GitLab needs repository and API access to its private project. A narrowly scoped project identity is preferred. For service operation, supply a mode-0600 environment file at the path in the example unit, or integrate your own secret manager. Keep tokens out of config.toml.
4. Prepare the agent's separate authenticated profile and runtime mounts using [the adapter guide](docs/adapters.md). Run `halfwild doctor` to test the tracker read, sandbox and CLI version.
5. Run `halfwild serve` in a terminal, or install the sample unit with `install -Dm644 examples/halfwild.service ~/.config/systemd/user/halfwild.service`, then `systemctl --user daemon-reload && systemctl --user enable --now halfwild`. The foreground and systemd entry points share the same lock. The service deliberately lets accepted workers survive a controller restart.
6. Add the selection label (default `halfwild`) to an open issue, optionally with `agent:codex`, `agent:claude`, `agent:opencode` or `agent:openclaw`. The agent's proposed edits must apply exactly to the checkout. After tests pass, the controller pushes a run-specific branch, creates a PR/MR targeting the configured base, and posts its link on the issue. Review and merge in the tracker.

## Observe and recover

```sh
halfwild status
halfwild explain example 17
halfwild wake
```

Declare dependencies in the issue description with `Depends on: #12, #15`. A `halfwild:blocked` label also holds admission. When a worker reports an issue dependency, HalfWild saves its checkpoint and releases its slot. The next observation after all blockers close makes it eligible again. Close the issue or remove the selection label to cancel it. An executing worker drains while retaining its slot, original proposal and files; the controller suppresses new publication when it observes cancellation. See [the recovery contract](docs/recovery.md) for lost acknowledgments and tracker write reconciliation.

HalfWild is distributed under the [MIT License](LICENSE). The deterministic suite runs with `python3 -m unittest discover -s tests -v`. CI also installs a clean copy and runs its restart demo. Normal CI has no model credentials.
