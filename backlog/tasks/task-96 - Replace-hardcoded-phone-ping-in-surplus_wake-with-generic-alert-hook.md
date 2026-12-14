---
id: TASK-96
title: Replace hardcoded phone-ping in surplus_wake with generic alert hook
status: To Do
assignee: []
created_date: '2026-12-14T10:45:37Z'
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
- [ ] #1 surplus_wake.py uses a configurable alert_command (unset/no-op by default) instead of hardcoded phone-ping
- [ ] #2 docs/quota.md documents the generic hook without assuming personal binaries
- [ ] #3 test_surplus.py covers the generic alert hook and default no-op behavior
<!-- AC:END -->
