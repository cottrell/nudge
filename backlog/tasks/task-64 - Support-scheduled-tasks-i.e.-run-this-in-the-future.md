---
id: TASK-64
title: Schedule backlog tasks (not-before ready filter in tasks dispatcher)
status: Done
assignee:
  - '@claude-0.1'
created_date: '2026-08-07T09:35:00Z'
updated_date: '2026-12-10T22:46:29Z'
labels: []
dependencies: []
references:
  - TASK-82
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Scheduling is a ready-filter in the tasks dispatcher, not a babysit feature. A task carries a not-before time; the dispatcher skips it until the clock passes it, on top of all existing filters (deps, labels, assignee, category, max_inflight). Backlog stays the log. Recurring work (e.g. Friday heavy review) = a task that is created/re-created with the next not-before.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 Task can declare a not-before timestamp (mechanism TBD: label like 'after-2026-10-09T09' vs description/frontmatter field; pick whichever backlog CLI can read in --json)
- [x] #2 Dispatcher candidate filter skips tasks whose not-before is in the future; applies identically in dry-run (tasks once -D) and live
- [x] #3 Not-before tasks do not consume max_inflight and are not chased or treated as stuck
- [x] #4 Dry-run output lists deferred tasks with their ready time
- [x] #5 Tests: future task skipped, past task claimed, composes with deps/category filters; docs in instructions tasks
<!-- AC:END -->

## Implementation Notes

<!-- SECTION:NOTES:BEGIN -->
2026-10-02: Parked. Backlog has no custom fields (dueDate is date-only deadline). Revisit if Backlog gains a start-time/custom field, or decide on a label convention. Scheduled messages are tracked separately (see send --at task).

Scope: this is about scheduling BACKLOG TASKS in the 'aiswarm tasks' dispatcher. It is NOT the comms-message scheduler: that is TASK-82 (aiswarm send --at), done. Use TASK-82 for timed reminders/nudges; use this only for deferring real backlog work. Reference: TASK-82.

2026-12-04: Still parked. In practice, 'aiswarm send --at <time> any "work on TASK-123"' (TASK-82, done) already covers scheduling work on a backlog task. Only build native not-before filtering in 'aiswarm tasks' if Backlog.md adds a start-time field or a label-based dispatcher gate is genuinely needed.
<!-- SECTION:NOTES:END -->

## Final Summary

<!-- SECTION:FINAL_SUMMARY:BEGIN -->
Label 'after:YYYY-MM-DDTHH:MM' (local; THH/date also parse; latest wins; unparseable never ready) defers a task. dispatch_once drops deferred rows before recover/claim (dry-run prints 'deferred TASK-NN until <t>'); chase_assigned skips deferred assignments and marks deferred_until in state; max_inflight ignores those. Tests: parse, future-skip/past-claim composing with deps+category (dry+live), no chase/inflight. Docs: docs/tasks.md, instructions tasks. Commit 917596a. Pre-existing unrelated failure: test_swarm_init_3x3_layout (models.yaml gpt-6.2-sol).
<!-- SECTION:FINAL_SUMMARY:END -->
