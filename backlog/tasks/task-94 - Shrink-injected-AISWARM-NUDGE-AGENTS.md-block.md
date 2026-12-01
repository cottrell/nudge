---
id: TASK-94
title: Shrink injected AISWARM/NUDGE AGENTS.md block
status: To Do
assignee: []
created_date: '2026-11-30T13:48:55Z'
labels: []
dependencies: []
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
The block injected into project AGENTS.md (e.g. notes-log) costs tokens every session and points at 'aiswarm instructions overview' (~4.6KB). Shorten the injected block to 2-3 lines (CLI name, 'aiswarm instructions overview' only when swarm active, no raw tmux send-keys) and consider making the overview lazy/only for swarm workers.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 Injected block <= ~10 lines
- [ ] #2 Overview not required reading for non-swarm sessions
<!-- AC:END -->
