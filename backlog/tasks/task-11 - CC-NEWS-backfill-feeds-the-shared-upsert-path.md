---
id: TASK-11
title: CC-NEWS backfill feeds the shared upsert path
status: To Do
assignee: []
created_date: '2026-12-01T11:47:00Z'
labels: []
milestone: m-7
dependencies:
  - TASK-4
  - TASK-6
documentation:
  - docs/decision-log.md
  - docs/architecture.md
priority: low
type: feature
ordinal: 8000
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Cuttable. A thicker corpus makes evaluation meaningful, and a batch writer next to the streaming one tests that older records never overwrite newer ones (D5, D12). Build only if checkpoint 3 is reached by 14:40 and the yield spike passes.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 Recent WARC files are streamed and filtered on WARC-Target-URI host before any HTML parsing
- [ ] #2 Matching records go through the same contract, normalizer and versioned upsert as RSS, with ingest_channel = ccnews
- [ ] #3 The same body policy checks as the fetcher apply
- [ ] #4 A CC-NEWS record never overwrites a page fetched later, verified by a test
<!-- AC:END -->
