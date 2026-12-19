---
id: TASK-97
title: >-
  Account for expiring one-time usage resets (e.g. Codex reset expiring Dec 26)
  in quota-gate
status: Done
assignee: []
created_date: '2026-12-17T20:29:04Z'
updated_date: '2026-12-19T11:31:56Z'
labels: []
dependencies: []
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
User has a one-time full usage reset for Codex expiring Dec 26. Investigate whether nudge can detect promotional/one-time reset credits from provider usage output, and/or add a config override (e.g. temporary reset/burn target with expiry date) so quota-gate encourages burning down current quota early to redeem the reset before expiry instead of holding.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 Check whether provider usage API/CLI exposes expiring one-time reset credits
- [x] #2 Support a temporary quota-gate override or expiring reset target in config so panes are allowed to burn down quota before the reset expiry
- [x] #3 Document the override in quota-gate help/docs
<!-- AC:END -->
