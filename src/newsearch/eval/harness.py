from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence
from uuid import UUID

import psycopg
from pydantic import BaseModel

from newsearch.db import get_connection
from newsearch.embeddings import load_embedding_model
from newsearch.eval.label import LabelsFile, load_labels
from newsearch.eval.metrics import (
    LabelFreeMetrics,
    LabelledMetrics,
    LanguageIndicativeMetrics,
    QueryRunRecord,
    compute_label_free_metrics,
    compute_labelled_metrics,
    compute_per_language_labelled_metrics,
)
from newsearch.eval.queries import EvalQuery, load_eval_queries
from newsearch.search import SearchMode, search_articles
from newsearch.settings import get_settings

DEFAULT_CONFIGS: tuple[SearchMode, ...] = ("lexical", "semantic", "hybrid", "hybrid_no_body")


class EvaluationReport(BaseModel):
    """Full evaluation report across retrieval configurations."""

    as_of: datetime
    query_count: int
    configs: list[str]
    metrics: dict[str, LabelFreeMetrics]
    labelled_metrics: dict[str, LabelledMetrics] | None = None
    per_language_indicative: dict[str, LanguageIndicativeMetrics] | None = None


def _grades_by_query(labels_file: LabelsFile) -> dict[str, dict[UUID, int]]:
    grades: dict[str, dict[UUID, int]] = {}
    for lbl in labels_file.labels:
        grades.setdefault(lbl.query_id, {})[lbl.article_id] = int(lbl.grade)
    return grades


def run_evaluation(
    conn: psycopg.Connection,
    model,
    queries: Sequence[EvalQuery],
    *,
    as_of: datetime | None = None,
    configs: Sequence[SearchMode] = DEFAULT_CONFIGS,
    limit: int = 10,
    labels_file: LabelsFile | None = None,
) -> tuple[EvaluationReport, dict[str, list[QueryRunRecord]]]:
    """Run lexical, semantic, hybrid, and/or hybrid_no_body evaluation frozen at as_of."""
    frozen_as_of = as_of or (labels_file.as_of if labels_file is not None else datetime.now(timezone.utc))
    if frozen_as_of.tzinfo is None:
        frozen_as_of = frozen_as_of.replace(tzinfo=timezone.utc)

    runs_by_config: dict[str, list[QueryRunRecord]] = {}
    metrics_by_config: dict[str, LabelFreeMetrics] = {}

    for mode in configs:
        config_runs: list[QueryRunRecord] = []
        for q_item in queries:
            t0 = time.perf_counter()
            resp = search_articles(
                conn,
                model,
                q_item.q,
                lang=q_item.filters.lang,
                sources=q_item.filters.sources,
                date_from=q_item.filters.date_from,
                date_to=q_item.filters.date_to,
                limit=limit,
                offset=0,
                mode=mode,
                as_of=frozen_as_of,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            config_runs.append(
                QueryRunRecord(
                    query_id=q_item.id,
                    freshness=q_item.freshness,
                    results=resp.results,
                    latency_ms=elapsed_ms,
                )
            )

        runs_by_config[mode] = config_runs
        metrics_by_config[mode] = compute_label_free_metrics(
            mode,
            config_runs,
            reference_time=frozen_as_of,
        )

    labelled_by_config: dict[str, LabelledMetrics] | None = None
    per_lang: dict[str, LanguageIndicativeMetrics] | None = None
    if labels_file is not None:
        grades = _grades_by_query(labels_file)
        labelled_by_config = {
            cfg: compute_labelled_metrics(cfg, runs_by_config[cfg], grades)
            for cfg in configs
        }
        per_lang = compute_per_language_labelled_metrics(runs_by_config, queries, grades)

    report = EvaluationReport(
        as_of=frozen_as_of,
        query_count=len(queries),
        configs=list(configs),
        metrics=metrics_by_config,
        labelled_metrics=labelled_by_config,
        per_language_indicative=per_lang,
    )
    return report, runs_by_config


def format_report_table(report: EvaluationReport) -> str:
    """Format label-free and (optional) labelled metrics into a readable ASCII/Markdown table."""
    lines = [
        f"Evaluation Report (as_of={report.as_of.isoformat()}, queries={report.query_count})",
        "-" * 101,
        (
            f"{'Config':<15} | {'Dup@10':>8} | {'TopPub':>8} | "
            f"{'MedAge(h)':>10} | {'ZeroRate':>8} | {'p50(ms)':>9} | {'p95(ms)':>9}"
        ),
        "-" * 101,
    ]
    for cfg in report.configs:
        m = report.metrics[cfg]
        med_age = f"{m.median_result_age_hours:.2f}" if m.median_result_age_hours is not None else "n/a"
        lines.append(
            f"{cfg:<15} | "
            f"{m.duplicate_rate_top10:>8.3f} | "
            f"{m.top_publisher_share:>8.3f} | "
            f"{med_age:>10} | "
            f"{m.zero_result_rate:>8.3f} | "
            f"{m.latency_p50_ms:>9.1f} | "
            f"{m.latency_p95_ms:>9.1f}"
        )
    lines.append("-" * 101)

    if report.labelled_metrics is not None:
        lines.extend([
            "",
            "Labelled Ranking Quality",
            "-" * 56,
            f"{'Config':<15} | {'nDCG@10':>9} | {'P@5':>9} | {'Recall@10':>10}",
            "-" * 56,
        ])
        for cfg in report.configs:
            lm = report.labelled_metrics[cfg]
            lines.append(
                f"{cfg:<15} | "
                f"{lm.ndcg_at_10:>9.3f} | "
                f"{lm.precision_at_5:>9.3f} | "
                f"{lm.recall_at_10:>10.3f}"
            )
        lines.append("-" * 56)

    if report.per_language_indicative is not None:
        lines.extend([
            "",
            "Per-Language Breakdown (INDICATIVE ONLY — small per-language sample, D23/D25)",
            "-" * 75,
            f"{'Lang':<6} | {'N':>3} | {'Config':<15} | {'nDCG@10':>9} | {'P@5':>9} | {'Recall@10':>10}",
            "-" * 75,
        ])
        for lang, lang_metrics in sorted(report.per_language_indicative.items()):
            for cfg in report.configs:
                lm = lang_metrics.metrics_by_config[cfg]
                lines.append(
                    f"{lang:<6} | "
                    f"{lang_metrics.query_count:>3} | "
                    f"{cfg:<15} | "
                    f"{lm.ndcg_at_10:>9.3f} | "
                    f"{lm.precision_at_5:>9.3f} | "
                    f"{lm.recall_at_10:>10.3f}"
                )
        lines.append("-" * 75)

    return "\n".join(lines)


def _parse_as_of(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run evaluation harness (lexical, semantic, hybrid, hybrid_no_body) with as_of freeze."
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
        default=None,
        help="Optional path to labels JSON file to compute nDCG@10, P@5, Recall@10 and per-language indicative breakdown.",
    )
    parser.add_argument(
        "--as-of",
        type=str,
        default=None,
        help="ISO-8601 timestamp to freeze corpus (indexed_at <= as_of). Defaults to labels as_of or now (UTC).",
    )
    parser.add_argument(
        "--configs",
        type=str,
        default="lexical,semantic,hybrid,hybrid_no_body",
        help="Comma-separated configurations to evaluate (default: lexical,semantic,hybrid,hybrid_no_body)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=10,
        help="Top-k results per query (default: 10)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write JSON evaluation report",
    )
    args = parser.parse_args(argv)

    queries_file = load_eval_queries(args.queries)
    labels_file: LabelsFile | None = None
    if args.labels is not None:
        labels_file = load_labels(args.labels)
        if labels_file is None:
            raise FileNotFoundError(f"Labels file not found: {args.labels}")

    if args.as_of:
        as_of = _parse_as_of(args.as_of)
    elif labels_file is not None:
        as_of = labels_file.as_of
    else:
        as_of = datetime.now(timezone.utc)

    configs = [c.strip() for c in args.configs.split(",") if c.strip()]
    for c in configs:
        if c not in DEFAULT_CONFIGS:
            raise ValueError(f"Invalid config {c!r}; expected one of {DEFAULT_CONFIGS}")

    settings = get_settings()
    needs_model = any(c in ("semantic", "hybrid", "hybrid_no_body") for c in configs)
    model = load_embedding_model(settings.embedding_model) if needs_model else None

    with get_connection(settings.database_url) as conn:
        report, _ = run_evaluation(
            conn,
            model,
            queries_file.queries,
            as_of=as_of,
            configs=configs,  # type: ignore[arg-type]
            limit=args.limit,
            labels_file=labels_file,
        )

    print(format_report_table(report))

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(report.model_dump(mode="json"), indent=2),
            encoding="utf-8",
        )
        print(f"Wrote report to {args.output}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
