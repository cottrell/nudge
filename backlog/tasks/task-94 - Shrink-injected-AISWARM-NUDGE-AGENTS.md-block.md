---
id: TASK-94
title: Shrink injected AISWARM/NUDGE AGENTS.md block
status: Done
assignee: []
created_date: '2026-11-30T13:48:55Z'
updated_date: '2026-12-04T11:50:29Z'
labels: []
dependencies: []
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
The block injected into project AGENTS.md (e.g. notes-log) costs tokens every session and points at 'aiswarm instructions overview' (~4.6KB). Shorten the injected block to 2-3 lines (CLI name, 'aiswarm instructions overview' only when swarm active, no raw tmux send-keys) and consider making the overview lazy/only for swarm workers.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 Injected block <= ~10 lines
- [x] #2 Overview not required reading for non-swarm sessions
<!-- AC:END -->

## Implementation Plan

<!-- SECTION:PLAN:BEGIN -->
1. Shrink agent_block_body() in swarm/init.py to <= 10 lines (2-4 concise bullets: CLI name, run aiswarm instructions overview only when working in an active swarm, no raw tmux send-keys, aiswarm this for paths). 2. Update/add tests in test_swarm.py asserting block length <= 10 lines and non-swarm sessions don't require reading overview. 3. Refresh this repo's AGENTS.md / GEMINI.md if applicable and run make test.
<!-- SECTION:PLAN:END -->

## Final Summary

<!-- SECTION:FINAL_SUMMARY:BEGIN -->
Shrank agent_block_body() in swarm/init.py from 18 lines (20 with markers) to 4 lines (6 with markers). Explicitly gated 'aiswarm instructions overview' to active swarm sessions only ('skip in non-swarm sessions'). Updated test_swarm.py assertions (including <= 10 lines check) and refreshed AGENTS.md/CLAUDE.md.
<!-- SECTION:FINAL_SUMMARY:END -->
