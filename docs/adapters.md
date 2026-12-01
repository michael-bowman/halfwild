# Coding agent profiles

All five adapters drive a noninteractive CLI. For each turn HalfWild clones the project into `runs/RUN/work`, checks out `halfwild/N` and starts the CLI there with the assignment: the issue text, any checkpoint and the short status protocol. The agent then does whatever the issue asks. HalfWild does not restrict its tools, inspect its changes, run tests or publish anything for it.

Agents run as the operator's user, in the environment HalfWild itself runs in. Whatever that environment can reach (Git credentials, cloud CLIs, tokens in environment variables) the agent can use. Give an agent only the access you want it to have, through its login profile, its environment and its own permission settings.

Each agent entry accepts:

| Key | Meaning |
|---|---|
| `command` | The CLI as an argv array, e.g. `["codex"]` or `["/usr/local/bin/claude"]`. Defaults to the adapter name. |
| `args` | Extra flags passed straight to the CLI, typically its permission mode. HalfWild adds none of its own. |
| `model` | The exact model for legacy (unnamed) routes. Named profiles set it instead. |
| `profile` | Optional directory used as the agent's `HOME`, for a separate subscription login. Without it the agent uses your own home and login. |
| `env` | Extra environment variables for the agent. |
| `timeout` | Seconds before a turn is stopped (default 3600). A stopped turn becomes uncertain because the agent may already have pushed. |

| Adapter | Headless invocation | Typical permission `args` |
|---|---|---|
| codex | `codex exec --json -m MODEL ARGS -` (request on stdin) | `["--dangerously-bypass-approvals-and-sandbox"]`, or `["-s", "workspace-write"]` for a narrower sandbox |
| claude | `claude -p --session-id RUN --model MODEL --output-format stream-json --verbose ARGS` (request on stdin) | `["--dangerously-skip-permissions"]`, or `["--permission-mode", "acceptEdits"]` plus allowed tools |
| opencode | `opencode run --standalone --format json -m MODEL ARGS --file runs/RUN/request.txt` | OpenCode's own `permission` configuration |
| openclaw | `openclaw --profile halfwild agent --local --agent main --model MODEL --session-id RUN --json ARGS --message-file runs/RUN/request.txt` | The `halfwild` OpenClaw profile's tool settings |
| antigravity | `agy --output-format stream-json --model MODEL ARGS -p -` (request on stdin) | `["--dangerously-skip-permissions"]` |

For example:

```toml
[agents.claude]
command = ["claude"]
args = ["--dangerously-skip-permissions"]
timeout = 3600
```

Agents also read their own configuration as usual, such as `AGENTS.md`, `CLAUDE.md`, skills and MCP servers from their home and the repository. That is how an operator gives a HalfWild agent the same tools and rules as an interactive session.

## Git and the tracker

HalfWild clones with the project's `token_env` token over HTTPS and does not store it in the clone. The agent pushes, opens reviews and comments with its own credentials, for example the operator's Git credential helper, `gh`/`glab` logins or a token in its environment. HalfWild's token only needs to read issues and clone.

The built-in trackers target github.com and gitlab.com by default. Set `host` on a project for a self-hosted GitLab (`host = "gitlab.example.edu"`, API at `/api/v4`) or GitHub Enterprise Server (`host = "github.example.com"`, API at `/api/v3`). A project's tracker, host and repository form its permanent identity.

## Named authentication profiles

An authentication profile names a login directory (used as `HOME`) and a method: `subscription` (the default) or `api`. A subscription route rejects API-key and bearer-token environment settings so that it cannot silently bill an API account. Several routes can share one login.

Some CLIs rotate a login's refresh token on every use. Set `exclusive = true` on that authentication profile and HalfWild runs one turn at a time with it. (`persist_claude_login = true` from earlier versions means the same thing.)

### Separate logins

To give HalfWild its own subscription login instead of yours, create a directory and sign the CLI in with it as `HOME`:

```sh
install -d -m700 "$HOME/.config/halfwild/profiles/claude"
HOME="$HOME/.config/halfwild/profiles/claude" claude   # complete the sign-in, then exit
```

The same pattern works for `codex login`, `opencode auth login` and `agy`. Anything else the agent should have in that home, such as a Git credential helper or `gh` login, has to be set up there too.

### Antigravity CLI

Antigravity CLI (`agy`) lets a Google AI subscription work the backlog. List models with `agy models` and use an exact name. Google enforces regional availability: a provider location rejection is classified as an account-level hold on that login, and other work continues.
