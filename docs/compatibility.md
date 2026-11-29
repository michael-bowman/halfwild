# Live compatibility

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


## Recovery checks

- All eight combinations passed the original live fixture run and the pre-release reliability rerun. Each successful fixture produced one linked change and one completion comment.
- The original runs exercised controller termination after acceptance. The OpenClaw CLI delivers its acceptance receipt alongside its final response. Separate pre-release runs on both trackers killed the controller while its native backend was active, before either acknowledgment or final response. The same worker finished successfully.
- Fault injection delayed a worker claim and dropped tracker responses after reviews and comments had been accepted. The dispatcher recovered the original worker and adopted the accepted remote records.
- In a single-slot dependency test, an agent checkpointed, another issue ran, and closing the dependency let the first issue resume. Separate cancellation and failure cases preserved the worker's files, released capacity and let eligible work proceed.
- A new unprivileged Linux user followed the quickstart, ran the credential-free restart demo and completed a real GitHub issue with Codex.

The deterministic tests exercise timing-sensitive controller, state and tracker paths without model calls. Actual agent sessions need a supported CLI, an authenticated profile and a working sandbox on the host. See the [recovery contract](recovery.md) for uncertain work and manual reconciliation.
