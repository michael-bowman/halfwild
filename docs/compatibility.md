# Compatibility

## v0.9.0: Gitea 28.4.0

Checked live on the maintainer's VPS on 2026-12-04 against a throwaway Gitea 28.4.0 (single binary, HTTPS on localhost with a self-signed certificate trusted through `SSL_CERT_FILE` and `GIT_SSL_CAINFO`), driven by a separate HalfWild instance with its own configuration and state, one slot and Claude Code 2.1.335 on `claude-sonnet-5-5`.

- **Selection and holds.** Three issues carried the project label: #1 `priority:2`, #2 `priority:1` with `halfwild:blocked`, #3 `priority:1` with `Depends on: #2`. HalfWild dispatched only #1; #2 waited as "tracker hold" and #3 as "dependency #2 is open" despite their higher priority.
- **One real turn.** The worker committed the requested file on `halfwild/1`, pushed it through an environment credential helper, opened and merged pull request #4 through the Gitea API with the token sent on standard input, commented with the link, closed #1 and reported `done`. HalfWild recorded #1 `done` ("closed on the tracker") about 20 seconds after the worker was accepted and removed its temporary directory. The merged pull request was not listed as an issue.
- **Reads.** `doctor` reached the repository; closure and comment activity (`since`) matched the server's state. No token appeared in HalfWild's state, logs or run directory.
- **Found and fixed during the run.** The first clone failed certificate verification because the clone ran with a scrubbed environment; it now keeps the certificate-authority settings.

## v0.8.3: Antigravity CLI 1.5.24

Checked live on the maintainer's VPS on 2026-12-04 with Antigravity CLI 1.5.24, `gemini-4-neon-high` on a Google AI subscription login, `GODEBUG=netdns=cgo` and IPv4 preferred.

- **The v0.8.2 invocation lost the assignment.** `agy -p -` with a question on standard input answered "Hi! How can I help you today?"; the same question as the `-p` argument answered it. `agy -p` without an argument and `--input-format stream-json` printed usage. A test now runs a stand-in CLI that reads only its `-p` argument through the real launcher.
- **Through HalfWild's launcher.** A first turn in a disposable Git repository read `request.txt` from the run directory, created and committed the requested file and replied `{"status":"done"}`; `native-route.json` recorded `gemini-4-neon-high` from the `init` event. A second turn resumed the conversation with `--conversation` and recalled the file's path.
- **Region.** Without `GODEBUG=netdns=cgo` the same host was refused with `FAILED_PRECONDITION (code 400): User location is not supported for the API use.` (exit code 3), which HalfWild holds as a location rejection on the login.
- **Usage limits.** No plan limit was reached during the check. The classifier follows the CLI's own messages ("You have exhausted your quota on this model.", "individual quota reached") and Gemini's `RESOURCE_EXHAUSTED` capacity message, in the result-event error envelope observed for the region refusal.

## v0.5.0

Session resume was checked against the real CLIs before release: Codex CLI resumed a thread by the `thread_id` from its `thread.started` event, and Claude Code resumed a session by the ID HalfWild assigned; both recalled a word from the previous turn. Process custody, deadlines, reports, wake, routing knobs and migrations are covered by the deterministic suite. Live results from running HalfWild's own backlog on the maintainer's projects are recorded below as they accumulate.

### Live: maintainer's VPS, 2026-12-01

HalfWild replaced the maintainer's private dispatcher on its GitLab projects, running Codex CLI 0.172 (GPT-6.2 Astra, medium reasoning, full access) as a systemd user service.

- **Disposable project, two dependent issues.** Each worker created its change, opened and merged a merge request and closed its issue in about a minute; the dependent issue started only after the first was closed. This run exposed that an issue the agent closes during its own turn was recorded as `cancelled`, fixed in v0.5.1.
- **Migrated in-flight issue.** An issue moved over from the previous dispatcher continued in its adopted git worktree (v0.5.2) with an imported checkpoint. After a 53-minute turn the worker shipped the change, closed the issue with its evaluation, and reported `done` with `halfwild report`; HalfWild recorded it `done` from the tracker and saved the Codex thread for resumption. The project's next issue started on the freed slot.

## v0.4.0: dispatcher only

v0.4.0 changes what an agent turn is: the agent now does the issue's work itself and reports a status. The deterministic suite covers scheduling, dependencies, routes, consultations, restarts, statuses, turn limits, tracker closure and the 0.1 and 0.3 database upgrades, and a test runs a stand-in CLI in the workspace through the real launcher. **No live agent or tracker runs have been recorded for this version yet.** The v0.2.0 and v0.3.0 results below exercised the earlier edit-and-verify contract and do not carry over.

## v0.3.0: Antigravity CLI adapter

Antigravity CLI 1.5.20 ran inside the HalfWild sandbox from a disposable copy of a dedicated signed-in profile, acknowledged the request through its `init` event (v0.8.3 found that the CLI never read the request from stdin). The provider then refused service for the test host's region, and HalfWild classified that refusal as an account-level hold on the login profile. A completed model turn and a verified fix on GitHub or GitLab have not been recorded yet.

## v0.2.0 fixture results

The release was exercised on private GitHub and GitLab fixture repositories. An independent clone of each verified fix passed the unchanged stage test, which failed on its parent. The audit checked the source-only diff, linked review and issue comment.

| Worker | Exact model requested | CLI version | GitHub | GitLab |
|---|---|---|---|---|
| Codex CLI | gpt-5.6-luna | 0.172.0 | Passed | Passed |
| Claude Code | claude-haiku-5-5 | 2.1.332 | Passed | Passed after subscription renewal |
| OpenCode standalone | openai/gpt-5.6-luna | 2.4.1 | Passed | Passed |
| OpenClaw embedded, OpenAI OAuth | openai/gpt-5.6-luna | 2026.11.3 | Passed | Passed |

In a dedicated overlap fixture, one dispatcher ran Claude Code on GitHub and OpenCode on GitLab concurrently. Process sampling observed both native CLIs and advancing CPU time for 8.45 seconds of overlap. Each produced a separately verified fix.

Each tracker completed an unattended three-issue auto-merge chain. Every later worker's base included the preceding fix. Each stage had one review, one linked issue comment and one closure event. A concurrently configured review-only project kept its verified review open. The fixture repositories allowed the tested merges. Exact-head check failures, approval waits, conflicts, and lost merge and closure responses were exercised separately with controlled tracker responses.

A nonexistent model was rejected live and a configured Codex subscription fallback delivered the fix. In another fixture, a running dispatcher resumed a held issue after its configuration changed. A Codex worker requested advice, its Claude consultant encountered a subscription rejection, and OpenCode provided advice at the same level. The original worker route applied it and published a passing fix. Both successful turns in that consultation used OpenAI.

After renewing the dedicated Claude subscription, the unchanged v0.2.0 release also passed a cross-provider consultation. The Codex worker asked for a byte-clamping expression and a public docstring. Claude supplied both, and the resumed Codex worker used the exact expression and wording in a verified GitHub pull request. An earlier control received unusable advice and failed its unchanged acceptance test before publication.

The deterministic suite includes two 44-issue scheduling exercises, bounded consultant escalation, persisted waits, tracker-write recovery and route cooldowns. An actual v0.1.0 in-flight demo worker survived a controller upgrade and produced one review. An unprivileged Linux namespace with an empty home installed the release and passed the offline restart demo. The private release record contains fixture identifiers, timestamps and checkout evidence.

## v0.1.0 historical baseline

These results cover seeded fixes in disposable repositories. Each case used the real tracker and coding CLI. Independent verification checked the source-only change, ran the unchanged test and counted the review and linked issue comment.

| Tracker | Agent | Model used for the fix | CLI | Live status |
|---|---|---|---|---|
| GitLab | Codex | gpt-5.6-luna | 0.172.0 | Verified |
| GitLab | Claude Code | claude-haiku-5-5 | 2.1.332 | Verified |
| GitLab | OpenCode standalone | openai/gpt-5.6-luna | 2.4.1 | Verified |
| GitLab | OpenClaw embedded, native Claude route | claude-cli/claude-haiku-5-5 | 2026.11.3 | Verified |
| GitHub | Codex | gpt-5.6-luna | 0.172.0 | Verified |
| GitHub | Claude Code | claude-haiku-5-5 | 2.1.332 | Verified |
| GitHub | OpenCode standalone | openai/gpt-5.6-luna | 2.4.1 | Verified |
| GitHub | OpenClaw embedded, native Claude route | claude-cli/claude-haiku-5-5 | 2026.11.3 | Verified |


### Baseline recovery checks

- All eight combinations passed the original live fixture run and the pre-release reliability rerun. Each successful fixture produced one linked change and one completion comment.
- The original runs exercised controller termination after acceptance. The OpenClaw CLI delivers its acceptance receipt alongside its final response. Separate pre-release runs on both trackers killed the controller while its native backend was active, before either acknowledgment or final response. The same worker finished successfully.
- Fault injection delayed a worker claim and dropped tracker responses after reviews and comments had been accepted. The dispatcher recovered the original worker and adopted the accepted remote records.
- In a single-slot dependency test, an agent checkpointed, another issue ran, and closing the dependency let the first issue resume. Separate cancellation and failure cases preserved the worker's files, released capacity and let eligible work proceed.
- A new unprivileged Linux user followed the quickstart, ran the credential-free restart demo and completed a real GitHub issue with Codex.

The deterministic tests exercise timing-sensitive controller, state and tracker paths without model calls. Actual agent sessions need a supported CLI, an authenticated profile and a working sandbox on the host. See the [recovery contract](recovery.md) for uncertain work and manual reconciliation.
