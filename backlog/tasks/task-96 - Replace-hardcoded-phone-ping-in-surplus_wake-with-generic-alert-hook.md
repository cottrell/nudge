---
id: TASK-96
title: Replace hardcoded phone-ping in surplus_wake with generic alert hook
status: Done
assignee: []
created_date: '2026-12-14T10:45:37Z'
updated_date: '2026-12-14T10:47:27Z'
field_updated_at:
  status: '2026-12-14T10:47:27.968Z'
  content: '2026-12-14T10:47:27.968Z'
labels: []
dependencies: []
references:
  - swarm/surplus_wake.py
  - docs/quota.md
priority: medium
type: enhancement
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
This is a public repo, so surplus_wake.py should not hardcode the personal phone-ping binary (and docs/quota.md shouldn't assume it). Replace it with a generic configurable alert_command (or notify_command) hook in surplus config that defaults to disabled/unset, and review whether any personal quota-chasing references (e.g. quota-gate in myhome) should be kept generic or out of public docs.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 surplus_wake.py uses a configurable alert_command (unset/no-op by default) instead of hardcoded phone-ping
- [x] #2 docs/quota.md documents the generic hook without assuming personal binaries
- [x] #3 test_surplus.py covers the generic alert hook and default no-op behavior
<!-- AC:END -->

## Final Summary

<!-- SECTION:FINAL_SUMMARY:BEGIN -->
Replaced hardcoded phone-ping with configurable surplus.alert_command (default no-op), merged from ~/.config/aiswarm/config.yaml -> repo .aiswarm/config.yaml (plus AISWARM_ALERT_CMD fallback). Updated docs/quota.md and test_surplus.py (21 passed).
<!-- SECTION:FINAL_SUMMARY:END -->
