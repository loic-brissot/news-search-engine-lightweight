---
id: TASK-3
title: >-
  Feed ingestion is order-independent, quarantines bad input and covers all
  configured feeds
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
priority: high
type: feature
ordinal: 3000
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Checkpoint 2. Write-path correctness is the top risk for an agent caller (D2): duplicates and stale overwrites pass silently into agent answers. Bad input must never block a feed or disappear without a count (D10, D13, D15).
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 An order-independence test applies a fixed record set in many random orders and always reaches the same final table, equal to applying it sorted by version
- [ ] #2 Items without updated or published dates are inserted once and never overwritten by the feed stage
- [ ] #3 Language follows the D10 rules and records language_source and language_conflict
- [ ] #4 Unprocessable items land in rejected_items, deduplicated by stage and payload hash, and can be replayed
- [ ] #5 Every poll writes a feed_polls row with counts by outcome
- [ ] #6 Raw feed responses are stored content-addressed in the raw archive
- [ ] #7 20 to 40 feeds across EN, FR and DE are polled on a schedule
<!-- AC:END -->
