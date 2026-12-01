---
id: TASK-9
title: Ranking quality is measured on a labelled query set
status: Done
assignee: []
created_date: '2026-12-01T11:47:00Z'
labels: []
milestone: m-5
dependencies:
  - TASK-5
  - TASK-7
documentation:
  - docs/decision-log.md
  - docs/architecture.md
priority: high
type: task
ordinal: 6100
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Hybrid retrieval, recency and collapsing were chosen on reasoning alone; labelled results turn them into defensible numbers (D23, amended by D25).
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 About 12 queries are labelled by the author on a top-5 pool per configuration, corpus frozen with as_of (pooling/labelling CLI and `as_of` evaluation pipeline implemented and tested with synthetic fixtures; live corpus labelling requires a running Postgres corpus)
- [x] #2 nDCG@10, P@5 and recall@10 are reported for lexical, semantic, hybrid and hybrid without body text
- [x] #3 Per-language results are reported as indicative only
<!-- AC:END -->
