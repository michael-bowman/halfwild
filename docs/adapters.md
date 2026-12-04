# Coding agent profiles

All five adapters drive a noninteractive CLI. The first turn on an issue clones the project into `workspaces/PROJECT/N` on branch `halfwild/N`; later turns reuse that clone and resume the agent's conversation. The assignment holds the issue text, any checkpoint, the turn deadline and how to report status with `halfwild report`. The agent's environment includes `HALFWILD_RUN`, `HALFWILD_RUN_DIR`, `HALFWILD_PROJECT` and `HALFWILD_ISSUE`, and `TMPDIR`, `TMP` and `TEMP` point at the issue's own temporary directory (`tmp/PROJECT/N` under the state root), which overrides any value in the agent's `env`. The agent then does whatever the issue asks. HalfWild does not restrict its tools, inspect its changes, run tests or publish anything for it.

Agents run as the operator's user, in the environment HalfWild itself runs in. Whatever that environment can reach (Git credentials, cloud CLIs, tokens in environment variables) the agent can use. Give an agent only the access you want it to have, through its login profile, its environment and its own permission settings.

Each agent entry accepts:

| Key | Meaning |
|---|---|
| `command` | The CLI as an argv array, e.g. `["codex"]` or `["/usr/local/bin/claude"]`. Defaults to the adapter name. |
| `args` | Extra flags passed straight to the CLI, typically its permission mode. HalfWild adds none of its own. |
| `model` | The exact model for legacy (unnamed) routes. Named profiles set it instead. |
| `profile` | Optional directory used as the agent's `HOME`, for a separate subscription login. Without it the agent uses your own home and login. |
| `env` | Extra environment variables for the agent. |
| `timeout` | Seconds before a turn is stopped and queued to resume (default 3600). |
| `grace` | Seconds processes the agent left running get before they are stopped (default 10). |
| `reasoning` | `low`, `medium`, `high` or `xhigh`; unset uses the CLI's default. Profiles can set it too, and a `reasoning:LEVEL` issue label overrides both. |
| `fast` | `true` for the CLI's fast mode (Codex only). |

| Adapter | Headless invocation | Typical permission `args` |
|---|---|---|
| codex | `codex exec --json -m MODEL ARGS -`, or `codex exec resume ... THREAD -` (request on stdin; reasoning via `model_reasoning_effort`) | `["--dangerously-bypass-approvals-and-sandbox"]`, or `["-s", "workspace-write"]` for a narrower sandbox |
| claude | `claude -p --session-id ID` or `--resume ID`, `--model MODEL [--effort LEVEL] --output-format stream-json --verbose ARGS` (request on stdin) | `["--dangerously-skip-permissions"]`, or `["--permission-mode", "acceptEdits"]` plus allowed tools |
| opencode | `opencode run --standalone --format json -m MODEL[#LEVEL] [--session ID] ARGS --file runs/RUN/request.txt` | OpenCode's own `permission` configuration |
| openclaw | `openclaw --profile halfwild agent --local --agent main --model MODEL --session-id ID [--thinking LEVEL] --json ARGS --message-file runs/RUN/request.txt` | The `halfwild` OpenClaw profile's tool settings |
| antigravity | `agy --output-format stream-json --model MODEL [--effort LEVEL] [--conversation ID] --disable-slash-commands ARGS -p "Carry out the HalfWild assignment in runs/RUN/request.txt."` | `["--dangerously-skip-permissions"]` |

For example:

```toml
[agents.claude]
command = ["claude"]
args = ["--dangerously-skip-permissions"]
timeout = 3600
```

Agents also read their own configuration as usual, such as `AGENTS.md`, `CLAUDE.md`, skills and MCP servers from their home and the repository. That is how an operator gives a HalfWild agent the same tools and rules as an interactive session.

## Per-profile overrides

A profile uses its adapter's settings unless it overrides them. That lets two profiles share one CLI but run it differently, for example a consultant that should advise rather than change anything:

| Key | Meaning |
|---|---|
| `args` | Replaces the agent's `args` for this profile. |
| `env` | Added to the agent's `env`, overriding variables with the same name. |
| `unset_env` | Variable names removed from the agent's environment, both the agent's `env` and the environment HalfWild inherited. |

```toml
[profiles.advisor]
adapter = "codex"
model = "your-account-model"
auth = "coding-subscription"
# Same full-access CLI, but without the worker's push credentials and token:
unset_env = ["GIT_CONFIG_COUNT", "GITLAB_TOKEN"]
# Or let the CLI enforce it, at the cost of network access for research:
# args = ["-s", "read-only"]
```

HalfWild only passes these settings through. Removing variables takes away the credentials they carry, but an agent without a sandbox can still use anything else its user can read, such as files in the home directory. To enforce a limit, use the CLI's own sandbox or a separate user or container.

## Git and the tracker

HalfWild clones with the project's token over HTTPS and does not store it in the clone. The token comes from the environment variable named by `token_env`, or from the output of `token_command` (for example a secret-manager lookup), cached for an hour and refreshed on 401/403. The `token_env` variable is removed from agents' environment unless the project sets `share_token = true`. The agent pushes, opens reviews and comments with its own credentials, for example the operator's Git credential helper, `gh`/`glab` logins or a token in its environment. HalfWild's token only needs to read issues and clone.

The built-in trackers target github.com and gitlab.com by default. Set `host` on a project for a self-hosted GitLab (`host = "gitlab.example.edu"`, API at `/api/v4`) or GitHub Enterprise Server (`host = "github.example.com"`, API at `/api/v3`). A project's tracker, host and repository form its permanent identity.

## Named authentication profiles

An authentication profile names a login directory and a method: `subscription` (the default) or `api`. The directory becomes the agent's `HOME`. A subscription route rejects API-key and bearer-token environment settings so that it cannot silently bill an API account. Several routes can share one login.

Set `exclusive = true` on an authentication profile only if the CLI cannot safely run several sessions on one login at the same time, for example because it rotates a refresh token on every use. HalfWild then runs one turn at a time with that login. (`persist_claude_login = true` from earlier versions means the same thing.)

### Separate logins

Giving HalfWild its own subscription login keeps its usage and sign-in apart from your interactive sessions. Prefer to keep your normal `HOME` and point the CLI at a separate configuration directory, if the CLI has a variable for one:

| CLI | Variable | Sign in once with |
|---|---|---|
| Claude Code | `CLAUDE_CONFIG_DIR` | `CLAUDE_CONFIG_DIR=DIR claude`, then `/login` |
| Codex | `CODEX_HOME` | `CODEX_HOME=DIR codex login` |

```toml
[auth_profiles.halfwild-claude]
method = "subscription"
profile = "~"            # keep your own home, tools and dotfiles

[agents.claude]
command = ["claude"]
args = ["--dangerously-skip-permissions"]

[agents.claude.env]
CLAUDE_CONFIG_DIR = "/home/you/.config/halfwild/profiles/claude"
```

The variable can also go in a profile's `env`, so one CLI can serve several logins. Instructions and skills for that login live in the same directory: for Claude Code, a `CLAUDE.md` there (it can import your own with a line such as `@/home/you/.claude/CLAUDE.md`) and a `skills` directory.

Pointing `profile` at a separate directory instead also works, and it is the only option for CLIs without such a variable. But the agent then gets that directory as `HOME`, so it no longer sees your Git configuration, credential helpers, CLI logins, secret-manager bootstrap files or anything else under your home. Each of those has to be set up again in that directory.

```sh
install -d -m700 "$HOME/.config/halfwild/profiles/opencode"
HOME="$HOME/.config/halfwild/profiles/opencode" opencode auth login
```

### Antigravity CLI

Antigravity CLI (`agy`) lets a Google AI subscription work the backlog. List models with `agy models` and use an exact name, such as `gemini-4-neon-high`. `agy` takes its prompt only as the `-p` argument and does not read standard input, so HalfWild leaves the assignment in `runs/RUN/request.txt` and the prompt tells the agent to read that file; the assignment's size is not limited by the command line. Slash-command expansion is turned off with `--disable-slash-commands`.

```toml
[profiles.neon]
adapter = "antigravity"
model = "gemini-4-neon-high"
auth = "google-ai"
fallbacks = ["opus"]          # a route on another adapter is fine

[auth_profiles.google-ai]
method = "subscription"
profile = "~"                 # the login made with an interactive `agy` sign-in

[agents.antigravity]
command = ["agy"]
args = ["--dangerously-skip-permissions"]

[agents.antigravity.env]
GODEBUG = "netdns=cgo"        # see the note on regions below
```

Google enforces regional availability. A provider location rejection ("User location is not supported", `LOCATION_NOT_ELIGIBLE`) is classified as an account-level hold on that login, and other work continues. A host whose IPv6 address geolocates to an unsupported region can still use IPv4: prefer IPv4 in `/etc/gai.conf` (`precedence ::ffff:0:0/96 100`) and set `GODEBUG = "netdns=cgo"` in the agent's `env`, because `agy`'s built-in Go resolver ignores `gai.conf`. An alias in a shell profile does not reach HalfWild's agents.

A Google AI plan limit ends the turn with an error such as `RESOURCE_EXHAUSTED (code 429): You have exhausted your quota on this model.`. HalfWild ends the run as `rejected` without counting a turn and holds the login until the reset time the error states ("Your quota will reset after 1h2m3s", a `retryDelay`, or an ISO-8601 time), or for five minutes when it states none, like any other usage limit. `agy usage` shows the plan's weekly and five-hour limits and when they reset.
