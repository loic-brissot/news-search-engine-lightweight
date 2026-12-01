from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal, Sequence
from uuid import UUID

import psycopg
from pydantic import BaseModel, Field

from newsearch.db import get_connection
from newsearch.embeddings import load_embedding_model
from newsearch.eval.queries import EvalQuery, load_eval_queries
from newsearch.schema import SearchResult
from newsearch.search import SearchMode, search_articles
from newsearch.settings import get_settings

DEFAULT_POOL_CONFIGS: tuple[SearchMode, ...] = ("hybrid", "lexical", "semantic")
RelevanceGrade = Literal[0, 1, 2]


class PooledCandidate(BaseModel):
    """Unique article candidate pooled from top-k results across configurations."""

    query_id: str
    query_text: str
    article_id: UUID
    title: str
    source_id: str
    source_name: str
    summary: str | None = None
    published_at: datetime | None = None
    retrieved_by: list[str] = Field(default_factory=list)


class RelevanceLabel(BaseModel):
    """Single human relevance judgment (0, 1, or 2)."""

    query_id: str
    article_id: UUID
    grade: RelevanceGrade
    title: str
    source_id: str
    source_name: str
    summary: str | None = None
    retrieved_by: list[str] = Field(default_factory=list)
    labelled_at: datetime


class LabelsFile(BaseModel):
    """Persisted relevance labels frozen at as_of."""

    as_of: datetime
    pool_top_k: int = 5
    labels: list[RelevanceLabel] = Field(default_factory=list)


def build_pool(
    conn: psycopg.Connection,
    model,
    queries: Sequence[EvalQuery],
    *,
    as_of: datetime,
    configs: Sequence[SearchMode] = DEFAULT_POOL_CONFIGS,
    top_k: int = 5,
) -> list[PooledCandidate]:
    """Pool top-k results per configuration for each query, deduplicated by article_id."""
    pooled: list[PooledCandidate] = []

    for q_item in queries:
        by_article: dict[UUID, PooledCandidate] = {}
        order: list[UUID] = []

        for mode in configs:
            resp = search_articles(
                conn,
                model,
                q_item.q,
                lang=q_item.filters.lang,
                sources=q_item.filters.sources,
                date_from=q_item.filters.date_from,
                date_to=q_item.filters.date_to,
                limit=top_k,
                offset=0,
                mode=mode,
                as_of=as_of,
            )
            for res in resp.results[:top_k]:
                if res.id not in by_article:
                    by_article[res.id] = PooledCandidate(
                        query_id=q_item.id,
                        query_text=q_item.q,
                        article_id=res.id,
                        title=res.title,
                        source_id=res.source.id,
                        source_name=res.source.name,
                        summary=res.summary,
                        published_at=res.published_at,
                        retrieved_by=[mode],
                    )
                    order.append(res.id)
                elif mode not in by_article[res.id].retrieved_by:
                    by_article[res.id].retrieved_by.append(mode)

        for aid in order:
            pooled.append(by_article[aid])

    return pooled


def pool_from_results(
    queries: Sequence[EvalQuery],
    results_by_query_and_config: dict[str, dict[str, Sequence[SearchResult]]],
    *,
    configs: Sequence[str] = DEFAULT_POOL_CONFIGS,
    top_k: int = 5,
) -> list[PooledCandidate]:
    """Build a deduplicated pool from pre-computed results (useful for offline tests)."""
    pooled: list[PooledCandidate] = []
    for q_item in queries:
        by_article: dict[UUID, PooledCandidate] = {}
        order: list[UUID] = []
        per_cfg = results_by_query_and_config.get(q_item.id, {})
        for cfg in configs:
            for res in list(per_cfg.get(cfg, []))[:top_k]:
                if res.id not in by_article:
                    by_article[res.id] = PooledCandidate(
                        query_id=q_item.id,
                        query_text=q_item.q,
                        article_id=res.id,
                        title=res.title,
                        source_id=res.source.id,
                        source_name=res.source.name,
                        summary=res.summary,
                        published_at=res.published_at,
                        retrieved_by=[cfg],
                    )
                    order.append(res.id)
                elif cfg not in by_article[res.id].retrieved_by:
                    by_article[res.id].retrieved_by.append(cfg)
        for aid in order:
            pooled.append(by_article[aid])
    return pooled


def load_labels(path: Path) -> LabelsFile | None:
    """Load existing labels file if it exists."""
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return LabelsFile.model_validate(data)


def save_labels(path: Path, labels_file: LabelsFile) -> None:
    """Persist labels file as formatted JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(labels_file.model_dump(mode="json"), indent=2),
        encoding="utf-8",
    )


def format_candidate_prompt(
    candidate: PooledCandidate,
    *,
    index: int,
    total: int,
) -> str:
    """Format a pooled candidate showing title, source, and summary."""
    summary_text = candidate.summary.strip() if candidate.summary else "(no summary)"
    return (
        f"\n[{index}/{total}] Query ({candidate.query_id}): {candidate.query_text}\n"
        f"Title  : {candidate.title}\n"
        f"Source : {candidate.source_name} ({candidate.source_id})\n"
        f"Summary: {summary_text}\n"
    )


def label_pool(
    candidates: Sequence[PooledCandidate],
    labels_path: Path,
    *,
    as_of: datetime,
    pool_top_k: int = 5,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> LabelsFile:
    """Interactively record 0/1/2 relevance grades for pooled candidates."""
    existing = load_labels(labels_path)
    if existing is not None:
        labels_file = existing
    else:
        labels_file = LabelsFile(as_of=as_of, pool_top_k=pool_top_k, labels=[])

    already_labelled = {(lbl.query_id, lbl.article_id) for lbl in labels_file.labels}
    pending = [c for c in candidates if (c.query_id, c.article_id) not in already_labelled]

    if not pending:
        output_fn("All pooled candidates are already labelled.")
        save_labels(labels_path, labels_file)
        return labels_file

    total = len(pending)
    for idx, candidate in enumerate(pending, start=1):
        output_fn(format_candidate_prompt(candidate, index=idx, total=total))
        while True:
            try:
                raw = input_fn("Grade [0=irrelevant, 1=partial, 2=relevant, s=skip, q=quit]: ")
            except EOFError:
                raw = "q"
            choice = raw.strip().lower()
            if choice in ("0", "1", "2"):
                grade: RelevanceGrade = int(choice)  # type: ignore[assignment]
                labels_file.labels.append(
                    RelevanceLabel(
                        query_id=candidate.query_id,
                        article_id=candidate.article_id,
                        grade=grade,
                        title=candidate.title,
                        source_id=candidate.source_id,
                        source_name=candidate.source_name,
                        summary=candidate.summary,
                        retrieved_by=candidate.retrieved_by,
                        labelled_at=datetime.now(timezone.utc),
                    )
                )
                save_labels(labels_path, labels_file)
                break
            if choice == "s":
                break
            if choice == "q":
                save_labels(labels_path, labels_file)
                output_fn(f"Saved {len(labels_file.labels)} labels to {labels_path}.")
                return labels_file
            output_fn("Invalid input. Enter 0, 1, 2, s, or q.")

    save_labels(labels_path, labels_file)
    output_fn(f"Done. Saved {len(labels_file.labels)} labels to {labels_path}.")
    return labels_file


def _parse_as_of(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Interactive relevance labelling CLI for pooled top-5 results per configuration."
    )
    parser.add_argument(
        "--queries",
        type=Path,
        default=Path("eval/queries.yaml"),
        help="Path to queries YAML/JSON file (default: eval/queries.yaml)",
    )
    parser.add_argument(
        "--labels",
        type=Path,
        default=Path("eval/labels.json"),
        help="Path to labels JSON file (default: eval/labels.json)",
    )
    parser.add_argument(
        "--as-of",
        type=str,
        default=None,
        help="ISO-8601 timestamp to freeze corpus (indexed_at <= as_of). Defaults to existing labels as_of or now.",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=5,
        help="Top-k results per configuration to pool (default: 5)",
    )
    args = parser.parse_args(argv)

    existing = load_labels(args.labels)
    if args.as_of:
        as_of = _parse_as_of(args.as_of)
    elif existing is not None:
        as_of = existing.as_of
    else:
        as_of = datetime.now(timezone.utc)

    queries_file = load_eval_queries(args.queries)
    settings = get_settings()
    model = load_embedding_model(settings.embedding_model)

    with get_connection(settings.database_url) as conn:
        candidates = build_pool(
            conn,
            model,
            queries_file.queries,
            as_of=as_of,
            top_k=args.top_k,
        )

    label_pool(candidates, args.labels, as_of=as_of, pool_top_k=args.top_k)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
