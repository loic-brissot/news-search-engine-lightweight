---
id: TASK-1
title: Local stack starts with the schema and source config applied
status: To Do
assignee: []
created_date: '2026-12-01T11:47:00Z'
labels: []
milestone: m-0
dependencies: []
documentation:
  - docs/decision-log.md
  - docs/architecture.md
priority: high
type: task
ordinal: 1000
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Every later stage needs a running Postgres with pgvector, the full schema, and publishers defined in config rather than code (D4, D14, D16). Putting the whole schema in the first migration avoids migration churn during a 3-hour build.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 docker compose up starts postgres (pgvector), worker and api from one image
- [ ] #2 Numbered SQL migrations are applied at startup and recorded in schema_migrations; rerunning applies nothing
- [ ] #3 config/sources.yaml with at least 3 feeds (EN, FR, DE) is validated by Pydantic at startup and an invalid file stops startup with a clear error
- [ ] #4 Valid sources are synced into the sources table
- [ ] #5 The embedding model is downloaded at image build time so the stack runs offline
<!-- AC:END -->
