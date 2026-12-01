---
id: TASK-2
title: One feed is indexed and searchable end to end
status: To Do
assignee: []
created_date: '2026-12-01T11:47:00Z'
labels: []
milestone: m-1
dependencies:
  - TASK-1
documentation:
  - docs/decision-log.md
  - docs/architecture.md
priority: high
type: feature
ordinal: 2000
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Checkpoint 1. A working slice must exist early, and it must use the real identity and versioned upsert logic from the start, because retrofitting identity is the classic failure (D2, D11, D12, D17).
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 Polling one feed uses conditional GET and stores items as stage-1 articles keyed by uuid5 of the normalized URL, with every URL form recorded as an alias
- [ ] #2 Each stored article has a tsvector (title and summary) and an e5 embedding of 'passage: title. summary'
- [ ] #3 GET /search returns hybrid results fused with RRF
- [ ] #4 A table-driven test covers URL normalization (tracking parameters, http/https, fragments, per-source keep rules)
- [ ] #5 A test shows that polling the same feed twice leaves row counts and updated_at unchanged
- [ ] #6 discovered_at and indexed_at are recorded on every article
<!-- AC:END -->
