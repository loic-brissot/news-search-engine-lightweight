---
id: TASK-6
title: Article bodies are fetched politely and indexed as a second stage
status: To Do
assignee: []
created_date: '2026-12-01T11:47:00Z'
labels: []
milestone: m-3
dependencies:
  - TASK-3
documentation:
  - docs/decision-log.md
  - docs/architecture.md
priority: high
type: feature
ordinal: 4000
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Checkpoint 3. Feed summaries are short, so body text improves lexical recall, but fetching must respect robots.txt, TDM opt-outs and per-host spacing, and must never erase feed data or overwrite newer content (D6, D7, D8, D9, D11, D12).
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 Fetch jobs are claimed with SKIP LOCKED only for hosts whose next_allowed_at has passed, so requests to one host are at least 5 seconds apart across any number of workers
- [ ] #2 robots.txt (cached 24h, 5xx means disallow), the tdm-reservation header and fetch_body: false all prevent body fetching and set the matching body_status
- [ ] #3 Transient failures retry with backoff and Retry-After, then end as body_status fetch_failed after 5 attempts while the article stays searchable
- [ ] #4 Stage 2 writes only page-owned columns, guarded by page_version, and recomputes the tsvector with body weight C
- [ ] #5 Canonical and post-redirect URLs become aliases; a canonical URL owned by another article sets duplicate_of on the later one
- [ ] #6 Body text is never returned by the API
- [ ] #7 enqueued_at, claimed_at, fetched_at and body_indexed_at are recorded
<!-- AC:END -->
