---
id: TASK-8
title: Freshness and body coverage are measured and served
status: To Do
assignee: []
created_date: '2026-12-01T11:47:00Z'
labels: []
milestone: m-5
dependencies:
  - TASK-6
documentation:
  - docs/decision-log.md
  - docs/architecture.md
priority: high
type: task
ordinal: 6000
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Freshness is the second risk for an agent caller (D2). The delay we control must be separated from the publisher's delay, and bursts must stay visible (D24). Missing body text can bias results by source and language (D8).
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 /stats returns p50, p95 and max per delay segment in 15-minute buckets over 24 hours, globally and per source
- [ ] #2 Publication-to-discovery is split with poll bounds into uncontrolled (at least prev_poll_at minus published_at) and controlled (at most discovered_at minus prev_poll_at)
- [ ] #3 Staleness per source is reported
- [ ] #4 CC-NEWS rows and rows with published_at_source = discovered are excluded from publication-based metrics; negative delays are clamped and counted
- [ ] #5 Body coverage is reported by source, language and body_status reason
<!-- AC:END -->
