---
id: TASK-5
title: Evaluation harness reports label-free ranking metrics
status: To Do
assignee: []
created_date: '2026-12-01T11:47:00Z'
labels: []
milestone: m-2
dependencies:
  - TASK-2
documentation:
  - docs/decision-log.md
  - docs/architecture.md
priority: medium
type: task
ordinal: 3200
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Ranking choices (D17, D18, D20) are only assertions without measurement, and the harness must exist before tuning (D23).
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 A query file holds about 12 queries covering entities, topics, recent events, FR and DE, cross-language and filtered queries
- [ ] #2 The harness runs lexical-only, semantic-only and hybrid configurations against a corpus frozen with as_of
- [ ] #3 It reports duplicate rate in the top 10, top publisher share, median result age, zero-result rate and latency p50/p95
- [ ] #4 A labelling CLI shows title, source and summary and records 0/1/2 grades for the pooled top 5 per configuration
<!-- AC:END -->
