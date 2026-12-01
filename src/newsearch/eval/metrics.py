from __future__ import annotations

import math
import re
import statistics
from collections import Counter
from datetime import datetime, timezone
from typing import Sequence
from uuid import UUID

from pydantic import BaseModel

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
