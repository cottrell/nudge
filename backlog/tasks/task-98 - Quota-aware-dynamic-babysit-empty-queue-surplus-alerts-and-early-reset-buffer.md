---
id: TASK-98
title: >-
  Quota-aware dynamic babysit, empty-queue surplus alerts, and early-reset
  buffer
status: To Do
assignee: []
created_date: '2026-12-19T11:20:45Z'
updated_date: '2026-12-19T11:31:56Z'
labels: []
dependencies: []
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Follow-up / umbrella with TASK-97 from council-data Dec 17-19 incident where Claude weekly quota reset with ~21% unused because the auto queue ran dry and babysit was off/gated. Covers four related gaps: (1) Expiring manual/promo reset overrides (TASK-97: e.g. Codex full usage reset expiring Dec 26 where user wants to exhaust quota early to redeem the reset before expiry, which standard quota-gate HOLD fights); (2) Dynamic babysit / category-routed scout that picks whichever idle pane currently passes quota-gate with the most surplus instead of hard-pinning scout/orchestrator to one provider; (3) Empty-queue + surplus low-water alert: when aiswarm tasks sees 0 ready candidates while an enabled pane passes quota-gate with surplus RISK, send a rate-limited phone-ping (e.g. once/12h); (4) Early-reset buffer in quota-gate since providers often reset earlier than advertised.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 Design/implement dynamic babysit target selection (pick idle pane passing quota-gate with highest surplus)
- [ ] #2 Add rate-limited phone-ping when aiswarm tasks queue is empty while a pane is in surplus RISK
- [x] #3 Add configurable early-reset safety buffer in quota-gate alongside TASK-97 expiring-reset burn override
- [ ] #4 Document the quota-burn / scout setup in aiswarm instructions
<!-- AC:END -->
