# Coding agent profiles

All five adapters use a noninteractive CLI. The dispatcher sends selected source files, tests and the issue text as context. The agent returns anchored text edits or a dependency checkpoint. The trusted runner accepts changes only to configured existing source files. The dispatcher targets small, independently testable fixes. It does not automatically grant write access to tests, invoke administrator tools, create new arbitrary files, or change project merge policy.

Each agent entry accepts `model`, an argv array called `command`, a private profile directory representing its home, optional environment overrides and a table of read-only executable/dependency mounts under `/opt`. Absolute host paths in mount values are operator choices. At execution, bubblewrap supplies a fresh PID namespace, private /tmp and /proc, system binaries, a read-only source tree and a disposable copy of the selected agent profile. Network is available for provider authentication and inference. Tests get a separate writable source copy and no network, authentication profile or tracker token. CLI profiles and runtime mounts are trusted inputs; keep profiles dedicated, permission-restricted and free of unrelated service credentials, hooks and plugins.

| Config key | Invocation and authentication setup |
|---|---|
| codex | Mount the standalone Codex runtime. Authenticate a dedicated Codex home through its CLI subscription login. Put that home's files under `.codex/` inside the profile. HalfWild uses `codex exec` with explicit model, read-only sandbox and an ephemeral thread. |
| claude | Mount the installed Claude native binary, e.g. as `/opt/bin/claude`. Use Claude's normal subscription sign-in with a dedicated home. Supply that profile and an explicit model. Headless print mode disables built-in tools and custom integrations; structured events identify the response. |
| opencode | Mount the OpenCode CLI. Use its standalone auth flow in a private home, or its credential export/import via a private pipe selecting only the desired OAuth identity. HalfWild invokes `run --standalone`; XDG state resolves under the disposable home. It never attaches to the default background service. |
| openclaw | Supply a dedicated OpenClaw profile named `halfwild` inside the home and all required runtime binaries. For an npm install, mount Node and the complete OpenClaw package with dependencies. Set `command` to Node plus the mounted openclaw.mjs. HalfWild uses `--profile halfwild agent --local` with a fresh session UUID. For a supported native CLI subscription route, mount that CLI, place it on the sandbox PATH and configure the profile's model. Keep messaging channels disabled. |
| antigravity | Mount the Antigravity CLI binary, e.g. as `/opt/bin/agy`. Sign in once with a dedicated home (see below). HalfWild runs `-p -` with the request on stdin, `--output-format stream-json`, `--disable-slash-commands` and an explicit model. It sets `AGY_CLI_DISABLE_AUTO_UPDATE` and `AGY_CLI_FORCE_FILE_TOKEN_STORAGE` inside the sandbox. |

For example, a Claude entry can use:

```toml
[agents.claude]
command = ["/opt/bin/claude"]
profile = "~/.config/halfwild/profiles/claude"
model = "claude-haiku-5-5"
[agents.claude.mounts]
"/opt/bin/claude" = "/absolute/path/to/your/claude-binary"
```

Use an explicit model that your account offers. Reauthenticate a profile when its login expires. Repository verification commands must be executable from the verifier's system PATH or the fixture itself. Bootstrap extra dependencies outside the verifier, or use a repository whose test suite runs with the system toolchain. No secrets, shell startup files or live sockets from an operator's regular home are mounted by default.

For OpenClaw, place the profile configuration under `.openclaw-halfwild/openclaw.json` within its dedicated home. Give the embedded agent a writable bootstrap workspace under `/home/agent` (the sandbox home), e.g. `agents.defaults.workspace = "/home/agent/fixture-session"` and `agents.defaults.skipBootstrap = true`. Source context is supplied explicitly in the request. The live native-Claude route used `tools.allow = []`, `gateway.mode = "local"`, the standalone Claude binary on PATH and the verified subscription login.

The built-in trackers target github.com and gitlab.com by default. Set `host` on a project for a self-hosted GitLab (`host = "gitlab.example.edu"`, API at `/api/v4`) or GitHub Enterprise Server (`host = "github.example.com"`, API at `/api/v3`). A project's tracker, host and repository form its permanent identity. Connection checks are read-only. A separate Bitwarden- or environment-backed operator credential can authorize tracker writes; it is never passed to a model process. This version requires repositories without symlinks or submodules for materialization, limits source context to 160 KB, and supports uniquely anchored edits to existing UTF-8 files. Consultant routes use the same adapter and sandbox contract and return advice to the operator-controlled scheduler.

### Standalone Codex on a new Linux user account

Install the supported standalone Linux CLI release and set the sample mount's host path to the directory containing `bin/codex`. For an operator-provided standalone distribution, copy its entire runtime directory including auxiliary executables. Test the host executable with `/absolute/path/to/runtime/bin/codex --version`.

Create a private profile before authenticating:

```sh
install -d -m700 "$HOME/.config/halfwild/profiles/codex/.codex"
CODEX_HOME="$HOME/.config/halfwild/profiles/codex/.codex" /absolute/path/to/runtime/bin/codex login
```

For a noninteractive host whose operator already has an authorized Codex file-backed subscription session, provision that session's `auth.json` through a secure file mount and run `install -m600 /path/to/provisioned/auth.json "$HOME/.config/halfwild/profiles/codex/.codex/auth.json"`. Remove the temporary mount after provisioning. Keep this dedicated profile and tracker credentials outside the repository. The foreground controller reads the tracker token from the environment variable named in the project configuration.

### Antigravity CLI with a Google subscription login

Antigravity CLI (`agy`) lets a Google AI subscription do HalfWild work without API billing. Install it, then sign in once with a dedicated home so the token is stored as a file HalfWild can copy into each disposable sandbox home:

```sh
install -d -m700 "$HOME/.config/halfwild/profiles/antigravity"
HOME="$HOME/.config/halfwild/profiles/antigravity" AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 agy
```

Complete the Google sign-in, exit, and confirm that `.gemini/antigravity-cli/antigravity-oauth-token` exists in the profile. Keep the profile free of `.gemini/config` rules, skills, hooks and plugins so HalfWild's request is the only instruction the agent sees. List models with `agy models` and use an exact name:

```toml
[agents.antigravity]
command = ["/opt/bin/agy"]
profile = "~/.config/halfwild/profiles/antigravity"
model = "gemini-3.8-flash-medium"
[agents.antigravity.mounts]
"/opt/bin/agy" = "/absolute/path/to/agy"
```

Antigravity CLI 1.5 cannot disable its built-in tools in headless mode. HalfWild never passes `--dangerously-skip-permissions`, mounts the source tree read-only, gives the agent a disposable home and keeps tracker tokens out of the sandbox. The network stays available for inference, so web tools remain reachable; use this adapter where that is acceptable for the repository. Google enforces regional availability: a provider location rejection is classified as an account-level hold on the login profile, and other work continues.

## Named authentication profiles

An authentication profile names a private home and a method (`subscription` by default, or `api`). Provision each home with just the indicated login method. The sandbox clears the host environment. A subscription route rejects API-key and bearer-token environment settings. Keep account credentials in the private backend profile, outside version control.

For a dedicated Claude CLI login that rotates OAuth credentials, set `persist_claude_login = true` on its auth profile. The trusted CLI can then update the dedicated home's `.claude/` directory. HalfWild serializes access to that directory, which can also retain CLI session metadata. Use a private, dispatcher-specific home, and point Claude-backed adapters for that login at the same directory. Leave this setting off for a disposable snapshot of an independently usable login.
