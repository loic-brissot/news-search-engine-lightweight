from __future__ import annotations

import math
import re
import statistics
from collections import Counter
from datetime import datetime, timezone
from typing import Mapping, Sequence
from uuid import UUID

from pydantic import BaseModel

from newsearch.eval.queries import EvalQuery
from newsearch.schema import SearchResult

_PUNCT_RE = re.compile(r"[^\w\s]", flags=re.UNICODE)
_WS_RE = re.compile(r"\s+")


def normalize_title(title: str) -> str:
    """Normalize a headline for exact/near-duplicate title comparison (D20)."""
    lowered = title.strip().lower()
    no_punct = _PUNCT_RE.sub(" ", lowered)
    return _WS_RE.sub(" ", no_punct).strip()


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Compute cosine similarity between two vectors."""
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def percentile(values: Sequence[float], p: float) -> float:
    """Compute linear-interpolated percentile (0 <= p <= 100)."""
    if not values:
        return 0.0
    if not 0.0 <= p <= 100.0:
        raise ValueError(f"Percentile must be in [0, 100], got {p}")
    sorted_vals = sorted(float(v) for v in values)
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (p / 100.0) * (len(sorted_vals) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return sorted_vals[low]
    frac = rank - low
    return sorted_vals[low] * (1.0 - frac) + sorted_vals[high] * frac


def compute_duplicate_rate(
    results: Sequence[SearchResult],
    *,
    k: int = 10,
    embeddings: dict[UUID, Sequence[float]] | None = None,
    similarity_threshold: float = 0.92,
) -> float:
    """Return fraction of redundant near-duplicate results in top-k (D20, D23).

    Two results are considered duplicates if their normalized titles match OR
    if both have embeddings with cosine similarity >= similarity_threshold.
    """
    top_k = list(results[:k])
    if len(top_k) <= 1:
        return 0.0

    representatives: list[SearchResult] = []
    duplicates = 0

    for item in top_k:
        norm_title = normalize_title(item.title)
        item_vec = embeddings.get(item.id) if embeddings else None
        is_dup = False

        for rep in representatives:
            if norm_title and norm_title == normalize_title(rep.title):
                is_dup = True
                break
            if item_vec is not None and embeddings is not None:
                rep_vec = embeddings.get(rep.id)
                if rep_vec is not None and cosine_similarity(item_vec, rep_vec) >= similarity_threshold:
                    is_dup = True
                    break

        if is_dup:
            duplicates += 1
        else:
            representatives.append(item)

    return duplicates / len(top_k)


def compute_top_publisher_share(results: Sequence[SearchResult], *, k: int = 10) -> float:
    """Return the maximum share of a single publisher in top-k results."""
    top_k = list(results[:k])
    if not top_k:
        return 0.0
    counts = Counter(r.source.id for r in top_k)
    return max(counts.values()) / len(top_k)


class QueryRunRecord(BaseModel):
    """Output of running a single eval query under a single configuration."""

    query_id: str
    freshness: str = "normal"
    results: list[SearchResult]
    latency_ms: float


class LabelFreeMetrics(BaseModel):
    """Aggregated label-free ranking metrics for one configuration (D23)."""

    config_name: str
    query_count: int
    duplicate_rate_top10: float
    top_publisher_share: float
    median_result_age_hours: float | None
    median_age_by_freshness: dict[str, float]
    zero_result_rate: float
    latency_p50_ms: float
    latency_p95_ms: float


def compute_label_free_metrics(
    config_name: str,
    runs: Sequence[QueryRunRecord],
    *,
    reference_time: datetime | None = None,
    embeddings: dict[UUID, Sequence[float]] | None = None,
) -> LabelFreeMetrics:
    """Compute all label-free ranking metrics across a list of query runs."""
    if not runs:
        return LabelFreeMetrics(
            config_name=config_name,
            query_count=0,
            duplicate_rate_top10=0.0,
            top_publisher_share=0.0,
            median_result_age_hours=None,
            median_age_by_freshness={},
            zero_result_rate=0.0,
            latency_p50_ms=0.0,
            latency_p95_ms=0.0,
        )

    ref_ts = reference_time or datetime.now(timezone.utc)
    dup_rates: list[float] = []
    pub_shares: list[float] = []
    all_ages_hours: list[float] = []
    ages_by_freshness: dict[str, list[float]] = {}
    zero_count = 0
    latencies: list[float] = []

    for run in runs:
        top10 = run.results[:10]
        latencies.append(float(run.latency_ms))

        if not top10:
            zero_count += 1
            continue

        dup_rates.append(compute_duplicate_rate(top10, k=10, embeddings=embeddings))
        pub_shares.append(compute_top_publisher_share(top10, k=10))

        for res in top10:
            age_hours = max(0.0, (ref_ts - res.published_at).total_seconds() / 3600.0)
            all_ages_hours.append(age_hours)
            ages_by_freshness.setdefault(run.freshness, []).append(age_hours)

    median_age = statistics.median(all_ages_hours) if all_ages_hours else None
    median_by_freshness = {
        lvl: statistics.median(vals)
        for lvl, vals in sorted(ages_by_freshness.items())
        if vals
    }

    return LabelFreeMetrics(
        config_name=config_name,
        query_count=len(runs),
        duplicate_rate_top10=statistics.mean(dup_rates) if dup_rates else 0.0,
        top_publisher_share=statistics.mean(pub_shares) if pub_shares else 0.0,
        median_result_age_hours=median_age,
        median_age_by_freshness=median_by_freshness,
        zero_result_rate=zero_count / len(runs),
        latency_p50_ms=percentile(latencies, 50.0),
        latency_p95_ms=percentile(latencies, 95.0),
    )


def compute_dcg(relevances: Sequence[int], *, k: int = 10) -> float:
    """Compute Discounted Cumulative Gain at k using 2^rel - 1 gain."""
    if k <= 0:
        return 0.0
    total = 0.0
    for rank, rel in enumerate(relevances[:k], start=1):
        if rel > 0:
            total += ((2**rel) - 1) / math.log2(rank + 1)
    return total


def compute_ndcg_at_k(
    ranked_ids: Sequence[UUID],
    grades: Mapping[UUID, int],
    *,
    k: int = 10,
) -> float:
    """Compute nDCG@k for graded relevance labels (0/1/2). Unlabelled items count as 0."""
    if k <= 0:
        return 0.0
    relevances = [int(grades.get(aid, 0)) for aid in ranked_ids[:k]]
    dcg = compute_dcg(relevances, k=k)
    ideal_relevances = sorted((int(g) for g in grades.values() if g > 0), reverse=True)[:k]
    idcg = compute_dcg(ideal_relevances, k=k)
    if idcg == 0.0:
        return 0.0
    return dcg / idcg


def compute_precision_at_k(
    ranked_ids: Sequence[UUID],
    grades: Mapping[UUID, int],
    *,
    k: int = 5,
) -> float:
    """Compute P@k with binary relevance (grade >= 1)."""
    if k <= 0:
        return 0.0
    hits = sum(1 for aid in ranked_ids[:k] if grades.get(aid, 0) >= 1)
    return hits / k


def compute_recall_at_k(
    ranked_ids: Sequence[UUID],
    grades: Mapping[UUID, int],
    *,
    k: int = 10,
) -> float:
    """Compute Recall@k over the pooled judged relevant set (grade >= 1)."""
    if k <= 0:
        return 0.0
    relevant_ids = {aid for aid, g in grades.items() if g >= 1}
    if not relevant_ids:
        return 0.0
    hits = sum(1 for aid in ranked_ids[:k] if aid in relevant_ids)
    return hits / len(relevant_ids)


class LabelledMetrics(BaseModel):
    """Aggregated labelled ranking quality metrics for one configuration (D23, D25)."""

    config_name: str
    query_count: int
    ndcg_at_10: float
    precision_at_5: float
    recall_at_10: float


class LanguageIndicativeMetrics(BaseModel):
    """Per-language labelled metrics, explicitly marked as indicative only (D23, D25)."""

    language: str
    query_count: int
    indicative_only: bool = True
    metrics_by_config: dict[str, LabelledMetrics]


def compute_labelled_metrics(
    config_name: str,
    runs: Sequence[QueryRunRecord],
    grades_by_query: Mapping[str, Mapping[UUID, int]],
) -> LabelledMetrics:
    """Compute mean nDCG@10, P@5, and Recall@10 across a sequence of query runs."""
    if not runs:
        return LabelledMetrics(
            config_name=config_name,
            query_count=0,
            ndcg_at_10=0.0,
            precision_at_5=0.0,
            recall_at_10=0.0,
        )

    ndcgs: list[float] = []
    p5s: list[float] = []
    r10s: list[float] = []

    for run in runs:
        grades = grades_by_query.get(run.query_id, {})
        ranked_ids = [r.id for r in run.results]
        ndcgs.append(compute_ndcg_at_k(ranked_ids, grades, k=10))
        p5s.append(compute_precision_at_k(ranked_ids, grades, k=5))
        r10s.append(compute_recall_at_k(ranked_ids, grades, k=10))

    return LabelledMetrics(
        config_name=config_name,
        query_count=len(runs),
        ndcg_at_10=statistics.mean(ndcgs),
        precision_at_5=statistics.mean(p5s),
        recall_at_10=statistics.mean(r10s),
    )


def compute_per_language_labelled_metrics(
    runs_by_config: Mapping[str, Sequence[QueryRunRecord]],
    queries: Sequence[EvalQuery],
    grades_by_query: Mapping[str, Mapping[UUID, int]],
) -> dict[str, LanguageIndicativeMetrics]:
    """Compute per-language labelled metrics across configs (marked indicative only)."""
    query_ids_by_lang: dict[str, list[str]] = {}
    for q_item in queries:
        query_ids_by_lang.setdefault(q_item.language, []).append(q_item.id)

    per_lang: dict[str, LanguageIndicativeMetrics] = {}
    for lang, qids in sorted(query_ids_by_lang.items()):
        qid_set = set(qids)
        metrics_by_config: dict[str, LabelledMetrics] = {}
        for cfg, runs in runs_by_config.items():
            lang_runs = [r for r in runs if r.query_id in qid_set]
            metrics_by_config[cfg] = compute_labelled_metrics(cfg, lang_runs, grades_by_query)

        per_lang[lang] = LanguageIndicativeMetrics(
            language=lang,
            query_count=len(qids),
            indicative_only=True,
            metrics_by_config=metrics_by_config,
        )

    return per_lang
