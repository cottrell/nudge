---
id: TASK-95
title: >-
  Quota rot detection: wake idle panes with filler work before weekly quota
  expires
status: To Do
assignee: []
created_date: '2026-12-10T22:43:16Z'
updated_date: '2026-12-10T22:43:25Z'
labels:
  - quota
  - babysit
  - tasks
dependencies: []
priority: high
type: feature
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
## Problem
Weekly AI quota expires unspent while swarm panes sit idle, and nothing notices until it is too late.

Example: Claude weekly reset 2026-12-11 05:00 with ~48% of the week unused. Each 5h session window can burn at most ~12.5 weekly pts (measured in ~/.local/share/aiswarm/quota-history.db: session -62/-63 vs weekly -8 in two heavy stretches). So the most that can still be spent = session windows left x ~12.5. That ceiling dropped below weekly-left at ~05:00 Dec 10, a full day before reset; after that the loss was locked in. The actual waste happened earlier: panes idle Dec 9 09:40-19:10 and Dec 10 00:10-08:16.

Why nobody noticed or acted:
1. `quota-gate` (gate_command; lives in ~/projects/notebooks/mybin/myhome/bin, outside this repo) said HOLD the whole time. It keeps a 15% reserve right up to reset (pointless just before reset), refuses anything below a fixed 6%/h burn instead of allowing a slower rate, and ignores the session-cap ceiling. At 22:23 Dec 10 it still said CLAUDE HOLD with 45% left and 6.3h to go.
2. Nothing wakes an idle pane. The tasks dispatcher only hands out backlog tasks, and the backlog was nearly empty.
3. aiswarm-quota.timer only records samples; it never warns anyone.

## Goal
No paid weekly quota expires unused when there was time to spend it.
- Detect early, while recovery is still possible, that a provider is on track to waste quota (state RISK).
- On RISK: let work through the gate, wake that provider's idle panes with useful filler work, and ping the human once.
- Detection is a plain CLI any agent can call; the wake-up trigger lives in nudge (idle agents cannot wake themselves).
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 A CLI (e.g. `aiswarm quota surplus [provider] --json`) reports per provider: weekly left, burnable ceiling, learned per-window cost, deadline, state OK/RISK/LOST
- [ ] #2 Per-window cost is learned from quota-history.db (d weekly / d session over heavy stretches), with fallback default when history is thin
- [ ] #3 RISK fires with lead time: weekly left > ceiling - margin, evaluated so it trips while recovery is still possible (not only when already lost)
- [ ] #4 `quota-gate` floor tapers to 0 as weekly reset approaches and it allows a reduced rate instead of all-or-nothing HOLD; RISK forces ALLOW
- [ ] #5 When RISK for a provider, dispatcher/babysit sends a surplus prompt to that provider's idle panes even with no assignable backlog task
- [ ] #6 Surplus prompt draws from a filler pool: backlog tasks labelled `filler`, else a fixed list (test coverage, review recent commits, doc drift, dead code, graphify refresh); agent commits work
- [ ] #7 One `phone-ping` per provider per RISK episode naming swarm and provider (no spam each sample)
- [ ] #8 Agent-facing instructions tell agents to check the surplus CLI before going idle
- [ ] #9 Test replays Dec 9-10 claude samples from quota-history.db and shows RISK tripping by ~05:00 Dec 10 or earlier
- [ ] #10 docs/quota.md documents surplus mode and config knobs
<!-- AC:END -->
