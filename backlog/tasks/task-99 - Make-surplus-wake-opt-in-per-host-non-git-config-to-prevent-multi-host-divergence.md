---
id: TASK-99
title: >-
  Make surplus-wake opt-in per host (non-git config) to prevent multi-host
  divergence
status: Done
assignee:
  - antigravity
created_date: '2026-12-20T00:43:38Z'
updated_date: '2026-12-20T01:10:01Z'
field_updated_at:
  status: '2026-12-20T01:10:01.189Z'
  assignee: '2026-12-20T01:09:17.499Z'
labels: []
dependencies: []
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
surplus_wake.py defaults to enabled=True for every running session_worker. When the same repo has an active aiswarm session on two hosts (e.g. bleepblop and devbox), both hosts fire surplus-wake filler tasks independently on main, causing duplicate work and large merge conflicts. Add a non-git per-host config (e.g. ~/.config/aiswarm/surplus.yaml or env var) and/or default enabled=False so only designated hosts run surplus-wake.
<!-- SECTION:DESCRIPTION:END -->
