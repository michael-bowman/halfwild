# Backlog release acceptance matrix

Compatibility baseline: v0.1.0. Each integration result must identify the worker route, tracker, base and verified head, issue, review, unchanged acceptance test and final state. Evidence is collected in the private release item.

| Area | Exercise | Required observation |
|---|---|---|
| Compatibility | Original configuration, populated v0.1 SQLite with running and waiting work; clean install and restart demo | Original run and waits retained, one review and working CLI |
| Scale | 40+ issues, multiple projects, mixed priorities, holds, cancellations, dependencies and restarts | Every issue accounted for; one coding worker per project; global limit respected |
| Routing | Legacy labels, explicit/project/global precedence, conflicts, denied routes, cooldown, correction, lost acknowledgment | Exact authorized route recorded, no competing fallback on uncertain acceptance |
| Live fallback | Nonexistent model, same/auth-approved alternate | Observable rejection and a real verified fix |
| Consultation | Diagnostic question, escalating evidence, rejection fallback, exhausted ladder, restart and dependency waits | Same issue receives advice; bounded calls; dependency needs no consultant |
| Live consultation | Different subscription CLIs for worker and consultant | Original issue applies advice and passes unchanged tests |
| Merge | Default review-only, opt-in merge, missing/failed checks, approval, changed head, conflict, ambiguous write | Exact verified head, target inclusion and reconciled closure before downstream launch |
| Live merge | Three dependent issues per tracker; simultaneous review-only project | Three merged fixes per tracker with dependent bases verified |
| Adapter integrations | Codex CLI, Claude Code, OpenCode, OpenClaw × GitHub and GitLab | Eight independently verified fixes and actual Claude/GitHub and OpenCode/GitLab overlap |

The [compatibility report](compatibility.md) records the executed integration matrix and the remaining subscription dependency. Deterministic failure injection and actual provider results are identified separately there.
