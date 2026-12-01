---
id: TASK-7
title: Search API ranks, filters, deduplicates and explains results for agent callers
status: To Do
assignee: []
created_date: '2026-12-01T11:47:00Z'
labels: []
milestone: m-4
dependencies:
  - TASK-6
documentation:
  - docs/decision-log.md
  - docs/architecture.md
priority: high
type: feature
ordinal: 5000
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
An agent caller needs filters that never empty truncated candidate lists, recency it can control, wire duplicates labelled rather than repeated, and enough metadata to state how current and certain results are (D17 to D22).
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 lang, sources, from and to filters apply inside both retrievers before the candidate limit; a test with a rare filter returns every matching article
- [ ] #2 freshness off, normal and high apply the D18 recency factors; trust_factor stays within 0.9 to 1.0
- [ ] #3 Near-duplicates (cosine >= 0.92 or identical normalized title) collapse into also_reported_by, and no publisher has more than 3 results per page unless the page cannot be filled otherwise
- [ ] #4 explain=true returns lexical_rank, semantic_rank, rrf_score, age_hours, recency_factor, trust_factor, final_score, collapsed_count and demoted_by_source_cap
- [ ] #5 site:, lang:, after: and before: operators are stripped from q and echoed in the applied parameters; explicit parameters win on conflict
- [ ] #6 Responses include applied parameters, index_as_of, candidate counts, published_at_source, matched_in and a summary of at most 300 characters
- [ ] #7 /articles/{id} follows duplicate_of; /sources, /stats and /health respond
- [ ] #8 Queries are logged without caller identifiers
<!-- AC:END -->
