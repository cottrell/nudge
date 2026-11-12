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

## Final Summary

<!-- SECTION:FINAL_SUMMARY:BEGIN -->
init now appends .aiswarm/session-ids.json to <root>/.gitignore (idempotent, skipped with --agents-only, respects --dry-run). Tests: new once-only test; flipped old 'init does not gitignore' assertion. make test: 188 passed.
<!-- SECTION:FINAL_SUMMARY:END -->
