---
id: TASK-4
title: CC-NEWS yield is measured against the go/no-go rule
status: To Do
assignee: []
created_date: '2026-12-01T11:47:00Z'
labels: []
milestone: m-2
dependencies:
  - TASK-1
documentation:
  - docs/decision-log.md
  - docs/architecture.md
priority: medium
type: spike
ordinal: 3100
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
The CC-NEWS backfill (D5) is only worth building if enough records match our publishers. A measured yield decides it instead of a guess.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 One or two recent CC-NEWS WARC files are streamed, not stored, and counted: total records, records on configured article_hosts, records with extractable title and date, by language
- [ ] #2 Projected corpus size for about 10 files is computed
- [ ] #3 The go/no-go result (threshold: about 200 usable articles per file) is recorded in the decision log under D5
<!-- AC:END -->
