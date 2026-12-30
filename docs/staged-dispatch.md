# Staged dispatch · 0.16.0

Opt in per project. The default scheduler, worker cap, subscription policy,
holds, issue ownership and tracker closure stay in effect. A turn keeps the
access it received at reservation. A label edit changes a future turn only.

```toml
[projects.example]
# Keep your existing tracker, repository, selection label and profiles.
max_workers = 3
staged_dispatch = true
```

## Worker procedure

Keep the project selection label. Set one optional preference such as
`halfwild:lane:coverage` or `halfwild:lane:reports`. An unassigned lane is flexible.
Use lowercase letters, digits, underscores or hyphens, starting with a letter.

| Next turn | GitLab, GitHub or Gitea labels | Scope |
|---|---|---|
| Prepare | `halfwild:parallel` | Isolated branch, tests, saved evidence and review |
| Verify | `halfwild:parallel` and `halfwild:verify` | Compare saved results and check for regressions |
| Routine integration | `halfwild:release` alone among the stage labels | Exclusive access to shared state. Only the frozen computation described below may overlap |
| Fully exclusive | No stage label | Migrations, infrastructure, a live operation, recovery or anything uncertain |
| Urgent | `halfwild:urgent` alone among the stage labels | Drain active work at natural checkpoints, then run fully exclusively |

Change labels together and report `--status continue` with a checkpoint before
switching stage. Keep the issue's branch, evidence, decisions and operation IDs.
The worker owns review, CI, releases, verification and recording results.
Do not add a release label until review and branch checks are ready. Recheck
the current base, exact head and required checks in the integration turn.
Never overlap two writers. Never leave a shared operation in flight.

For a sample that needs time, add `halfwild:measurement` before reporting
`--status continue --not-before TIME --checkpoint "..." --reason "..."`.
Include baseline, revision, useful sample window and next action. Keep or
switch stage according to the **next** operation. While the measurement
label is present, routine comments and edits cannot cancel this timed wait.
Check current scope and comments on resume. An operator can use
`halfwild requeue PROJECT ISSUE --reason "..."` to end a timed wait.
Tracker holds and dependencies still apply. Remove the measurement label
for ordinary waits. Owner replies still wake agent-reported blocks.
Never remove an owner hold to change stages.

## Admission

The existing SQLite reservation transaction counts every worker against
the same project and global limits. Among eligible parallel turns it favors
explicit priority, an underrepresented lane, then the longest ready wait.
After 90 minutes of readiness, oldest goes first within its class in the
project. This does not bypass urgent work or any hold. A ready writer lets
running readers finish. After a writer, waiting parallel work gets one wave
before another routine writer. No slot is dedicated to a lane. Projects
with fewer running workers retain their preference.

An uncertain run or a live turn from before the upgrade prevents new overlap.
Rejected or blocked routes cannot reserve space. `halfwild status --table`
shows stage and lane. `explain` includes the measurement flag and ready time.
The additive dispatches table records the run, stage, lane, ready time,
reservation and optional snapshot receipt. Existing schema 8 jobs are
untouched. For rollback, pause admission, drain the project's workers, remove
special labels and set staged_dispatch to false, then resume. No table
removal is needed. Older versions ignore the extra table.

## Optional frozen computation

This Linux option requires Bubblewrap with user namespaces, /usr/bin/python3,
and the /usr/lib and /usr/lib64 runtime layout. Configure an operator-reviewed
standard-library script and a fixed data file outside agent workspaces. Pin
the exact bytes in the trusted configuration. Use a new name for each revision.

```toml
[projects.example.snapshots.sample]
issue = 42
script = "/absolute/path/to/reviewed.py"
script_sha256 = "<64 lowercase hex digits>"
input = "/absolute/path/to/approved.csv"
input_sha256 = "<64 lowercase hex digits>"
```

Add `halfwild:snapshot:sample` alongside `halfwild:parallel` on the configured
issue. The first turn is a local program, with no subscription session,
repository, tracker access, home directory, inherited credentials or host
network. It consumes a worker slot, a turn and runtime. The program receives
a private copy of its input on stdin and writes one JSON object to stdout.
Limits are 256 KiB of code, 64 MiB of input, 1 MiB of output, 512 MiB address
space, 120 CPU seconds and at most 180 seconds elapsed. Failure holds the issue
for inspection. Never use this for untrusted scripts or to run an agent.

Only this confined process can run during a routine release. Its output
path goes into the checkpoint. Store required evidence before issue cleanup.
After a successful receipt the next turn is ordinary parallel work with the
normal model, CI and access rules. Remove the consumed snapshot label at
handoff. No tracker text is a command or path. No sandbox failure falls
back to running a program outside the sandbox.
