---
id: TASK-93
title: add .aiswarm/session-ids.json to .gitignore in the init
status: Done
assignee:
  - '@david'
created_date: '2026-11-12T14:07:00Z'
updated_date: '2026-11-12T14:08:00Z'
labels: []
dependencies: []
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
aiswarm init ... should do the .gitignore as well
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 aiswarm init adds .aiswarm/session-ids.json to project .gitignore
<!-- AC:END -->

## Implementation Plan

<!-- SECTION:PLAN:BEGIN -->
1. Add write_gitignore_entry() in swarm/init.py
2. Call it from init() when not agents_only
3. Idempotent: skip if line already present
4. Tests: once-only test; flip old no-gitignore assertion
<!-- SECTION:PLAN:END -->

## Final Summary

<!-- SECTION:FINAL_SUMMARY:BEGIN -->
init now appends .aiswarm/session-ids.json to <root>/.gitignore (idempotent, skipped with --agents-only, respects --dry-run). Tests: new once-only test; flipped old 'init does not gitignore' assertion. make test: 188 passed.
<!-- SECTION:FINAL_SUMMARY:END -->
