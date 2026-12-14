# Release acceptance matrix

Since v0.4.0 HalfWild is a dispatcher only: the agent owns the work and the tracker owns completion. Each live result must identify the worker route, tracker, issue, branch, the agent's reported status and the final tracker state. Evidence is collected in the private release item.

| Area | Exercise | Required observation |
|---|---|---|
| Compatibility | Populated v0.1 and v0.3 SQLite with running, waiting, publishing and review work; clean install and restart demo | Original runs and waits retained; unfinished 0.3 publications held for the operator; working CLI |
| Scale | 40+ issues, multiple projects, mixed priorities, holds, cancellations, dependencies and restarts | Every issue accounted for; only tagged workers overlap within a project, exclusive turns drain, project and global caps respected |
| Routing | Legacy labels, explicit/project/global precedence, conflicts, denied routes, cooldown, correction, lost acknowledgment | Exact authorized route recorded, no competing fallback on uncertain acceptance |
| Dispatch contract | `done`, `continue`, `blocked`, `depends_on` and missing statuses; turn limit; tracker closure; reopened issue; requeue | Phase follows the status and the tracker only; work is never inspected |
| Live fallback | Nonexistent model, same/auth-approved alternate | Observable rejection, then the alternate route closes the issue |
| Consultation | Question, escalating evidence, rejection fallback, exhausted ladder, restart and dependency waits | Same issue receives advice; bounded calls; dependency needs no consultant |
| Live dispatch | Each adapter on GitHub and GitLab, at least one on Gitea, plus a dependent pair | The agent pushes `halfwild/N`, closes or hands off the issue, and the dependent starts only after closure |

The [compatibility report](compatibility.md) records executed results by version, separating deterministic tests from live provider runs.
