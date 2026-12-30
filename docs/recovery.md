# Dispatch and recovery contract

HalfWild uses its own private state directory (default `~/.local/state/halfwild`), Unix control socket, SQLite database, one persistent clone per issue under `workspaces/PROJECT/ISSUE`, one temporary directory per issue under `tmp/PROJECT/ISSUE` and one directory per run under `runs/`. The temporary directory is the agent's `TMPDIR`; it survives running, held, waiting and queued periods and is removed `tmp_retention_hours` (default 24, per project or global) after HalfWild first sees the issue done (closed on the tracker), once no run for it is live; a reopened issue keeps or recreates it. Each removal is logged as an event and on the service's standard error with the path and the space freed. Empty `tmp/PROJECT` directories of projects with no unfinished issue are removed too. `tmp_cleanup = false` turns this off and `tmp_cleanup = "report"` logs what would be removed without deleting. Only real directories inside `tmp/` are removed, and symlinks are never followed. `halfwild doctor` reports its size and any orphaned directories (issues no longer tracked); those are safe to delete by hand once nothing has them open. Before a schema migration it saves `halfwild.sqlite.bak-vN-TIME`. Use `--root` and `--config` before the subcommand to choose a different instance. Keep the state root on a reliable local filesystem.

1. The tracker reader pages through selected open issues and checks same-repository dependencies against authoritative issue state. A tracker read failure prevents new admission for that project. Lower numeric priority labels such as `priority:1` win; the scoped form `priority::1` (GitLab, or any tracker with such a label) means the same. When an issue carries several priority labels, in either form, the lowest number counts. Issues without one have priority 3.
2. A SQLite immediate transaction checks global slots and reserves a run. The same transaction counts reserved, accepted and uncertain workers against global and project limits. In default mode only tagged parallel workers may overlap. In [staged dispatch](staged-dispatch.md), a routine release may also overlap a confined snapshot process. An uncertain worker prevents new worker admissions for its project until resolved. Model, agent and issue are pinned for the run. The controller clones the repository, writes the assignment and launches a detached worker, which claims the exact reserved ID with a conditional write. Duplicate launch notifications cannot start the same turn twice.
3. The controller may restart while a worker is in flight. The worker runs outside the controller's lifetime and saves the agent's status in `runs/RUN/reply.json`. PID, process start time and kernel boot ID distinguish old and reused processes. A saved status is recorded after a crash without rerunning the turn. If the worker itself disappears without a saved status, the run becomes uncertain and keeps its slot.
   Within a turn, the worker is a child subreaper: anything the agent starts stays in its process tree, even if it detaches. At the deadline (`timeout`, default 3600 s) the tree is stopped and the issue is queued to resume; `stop-requested` appears in the run directory shortly before. When the CLI exits, processes it left behind get `grace` seconds (default 10), then are stopped and listed in `agent.log`. A CLI error after the turn started also resumes, unless the CLI reported a usage limit (see [Routing](#routing-and-consultation)); one before it started marks the run failed.
4. The agent's status decides the next step (see the README). The tracker decides completion: when a tracked issue is closed it becomes `done`, whatever the agent reported. A reopened or relabelled issue is picked up again as new work.

## Upgrading from 0.13

Schema 8 backs up the database and adds a clock for each new worker run.
Existing workers keep their assignments. Time spent on older versions is
excluded. If a worker disappears after launch and its elapsed time is unknown,
the full assigned slice counts once. Check the original run before resolving it.
An exhausted issue cap survives a requeue. Raise the matching label or remove
it to restore the normal defaults.

Before a rollback, block issues that rely on execution labels and let active
workers finish. Version 0.13 ignores these labels. Keep the current database
and receipts so completed work and outstanding runs stay accounted for.

## Upgrading from 0.12

Schema 7 backs up an existing database and replaces the unique project slot
index with a non-unique index. Pre-upgrade workers stay exclusive. To roll
back, set each project limit to one and drain to at most one worker per
project before starting 0.12. The old dispatcher can open the migrated database.
Keep current recovery records when rolling back.

## Phases

| Phase | Meaning | Operator action |
|---|---|---|
| `queued`, `running` | Waiting for a slot, or a worker is active | None |
| `waiting` | Dependency, timed wait, route hold, consultation, or the selection label was removed | Usually none; `explain` shows the reason and, for a timed wait, `not_before` |
| `handed_off` | The agent reported `done`; the issue is still open (for example, a review awaits people) | Close the issue, or comment on it if more work is needed |
| `held` | The agent is blocked, reached `max_turns`, ran out of consultations, or ended without a status | Comment on the issue (that wakes it), or `halfwild requeue PROJECT ISSUE --reason "..."` |
| `done` | Closed on the tracker | None |
| `failed` | A definite failure before the agent started, such as a failed clone | Fix the cause, then `requeue` |
| `uncertain` | The agent may have done work, but no status was saved (crash or timeout) | Inspect, then `resolve` |
| `draining`, `cancelled`, `cancelled-uncertain` | The issue was closed or deselected while a worker was active | None, or `resolve` for an uncertain outcome |

`halfwild explain PROJECT ISSUE` prints the phase, reason, route and every run. Each run directory keeps the assignment (`request.txt`), the agent's full output (`agent.log`), the reported status (`status.json`) and the settings used (`native-route.json`). These files can contain private source and should stay in the state directory.

New non-system comments or a changed title or description after a turn ended wake a `held` or `handed_off` issue once; the hold label (`hold_label`, default `halfwild:blocked`) keeps it asleep. Comments on a linked review do not count; mention them on the issue. Agent conversations are resumed per issue and role; `halfwild requeue PROJECT ISSUE --fresh --reason "..."` starts a new one. `halfwild pause PROJECT --reason "..."` stops new turns for a project (active ones finish) and `halfwild resume PROJECT` lifts it. Set `notify` (a command that receives a JSON event on stdin) or `notify_url` (a webhook) to hear once about each held, failed or uncertain issue and each login or route hold.

For an uncertain run, inspect the original worker, `agent.log` and the tracker (branch `halfwild/N`, reviews, issue comments). When the original execution has ended, stop the controller and run `halfwild resolve RUN agent --confirmed-absent "evidence reference"`. This preserves the old identity, records the decision and permits a new turn, which continues the agent's pushed branch if there is one.

`max_turns` (1 to 50, default 5) limits consecutive `continue` turns per issue. `halfwild requeue` resets the count.

## Timed waits

When work has to wait for real time to pass, the agent reports `halfwild report --status continue --not-before TIME --reason "..."` (TIME is ISO-8601, UTC unless an offset is given, or `+N` with `m`, `h` or `d`; at most 30 days ahead). The issue moves to `waiting` with the reason `timed wait until TIME: ...`, its slot is released, no notification is sent, and the next tick after TIME queues the issue again with its checkpoint and conversation. A timed wait resets the consecutive-turn count like any other pause, so a long wait never exhausts `max_turns`. New issue activity wakes it early except for staged waits labelled `halfwild:measurement`; the hold label keeps it asleep; `halfwild requeue PROJECT ISSUE --reason "..."` ends it now. Operators can set one themselves with `halfwild wait PROJECT ISSUE --until TIME --reason "..."` on an idle (held, handed-off, waiting or queued) issue. The wait is stored in the database and survives controller restarts. Use `blocked` only when a person has to act.

## Routing and consultation

`profile:NAME` selects one enabled route for a project. The project default precedes the dispatcher default. An existing `agent:NAME` label uses the legacy agent setting on a legacy project; on a project with named profiles it requires exactly one enabled route using that adapter. Conflicting labels and unauthorized routes appear in `explain`. The worker normally resumes its accepted route across turns and waits. Keep an accepted route's model and login available when editing configuration.

A definitive model rejection disables that exact configured route. Account-level usage rejections place a hold on the selected login until the reset the CLI reports: Claude Code's structured `usage_limit_reached` error with `resetsAt`, a `resets_at` time, or a reset clock time stated in UTC; without one HalfWild retries after five minutes. A turn refused this way ends `rejected` and does not count toward `max_turns`. New work tries the configured fallbacks. An API-authenticated fallback for new work requires `allow_api_fallback = true` on the project.

An idle subscription worker can [change subscriptions](../README.md#when-a-subscription-runs-out)
when its provider usage hold has more than 30 minutes left. The normal dispatch
pass checks existing holds for the model and login. Short waits, other rejection
types and `halfwild:fallback:off` preserve the existing assignment. No usage
source or extra polling is required.

The slot reservation transaction records the new route, clears only the
previous worker session and logs the handoff. Until then the previous session
remains available. The new worker gets the same workspace, scratch directory,
last saved checkpoint and consultation history. Its conversation starts fresh.
Verify any unfinished operation before retrying. Look for the old and new
profiles in the run event or service log. No migration is needed.

A profile with `min_remaining_percent` steps aside earlier, while its login's measured allowance is under the threshold ([early fallback](../README.md#early-fallback)); unknown or stale readings never hold a route back, and `halfwild usage` shows the readings and the resulting routes. After correcting a login or route, stop the controller, run `halfwild release-route NAME --reason "what changed"`, then restart. Changing the exact model also changes the route's identity.

A project can configure `consultants = ["first", "second"]`. A worker may follow up with the same consultant (`--follow-up`), up to `consultation_exchanges` (default 3) per consultation and `max_consultations` (default 3) per issue; later consultations use the next rung, staying on the last. Every listed route and its permitted fallback must be in `enabled_profiles`. An issue may select a starting rung with `consultant:NAME`. A worker submits a question, what it tried and what it observed. The dispatcher stores the evidence and advice with the issue and returns them on the worker's next turn. Every useful answer advances the ladder; an exhausted ladder holds the issue. An unusable consultant answer moves to the next enabled fallback for that level, and `consultant_attempts_per_route` (default 2) bounds provider refusals. The separate `consultant_slots` setting defaults to one. A consulting issue releases its worker slot.

The controller checks its configuration between ticks and applies valid changes without a restart. Project names stay bound to their original tracker repositories in SQLite. To replace the pinned route of a waiting issue whose model or login is permanently unavailable, stop the controller, adjust its selection and run `halfwild reroute PROJECT ISSUE --reason "reason and evidence"`.

## Upgrading from 0.3

Remove `context`, `editable`, `test`, `test_timeout`, `max_attempts`, `auto_merge`, `min_approvals` and `required_checks` from each project; the controller refuses to start while they are present. Agent `mounts` are no longer used. Jobs left in `publishing` or `merging` are held with an explanation (finish them on the tracker, then requeue), and `review` jobs become `handed_off`.

## Moving work in from another dispatcher

Point HalfWild at the same selection labels, and for each in-flight issue place or symlink its existing checkout or git worktree at `workspaces/PROJECT/ISSUE` under the state root before the first turn; HalfWild adopts it as-is, including uncommitted files and its current branch. Put the previous dispatcher's last checkpoint on the issue (or in the workspace) so the first HalfWild turn can find it. Pause the project (`halfwild pause`) until the other dispatcher has finished any active run on it.
