from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from newsearch.eval.metrics import (
    QueryRunRecord,
    compute_duplicate_rate,
    compute_label_free_metrics,
    compute_top_publisher_share,
    cosine_similarity,
    normalize_title,
    percentile,
)
from newsearch.schema import SearchResult, SearchResultSource


def _make_result(
    title: str,
    source_id: str = "bbc",
    published_at: datetime | None = None,
) -> SearchResult:
    return SearchResult(
        id=uuid4(),
        title=title,
        url=f"https://example.com/{uuid4()}",
        source=SearchResultSource(id=source_id, name=source_id.upper()),
        published_at=published_at or datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
        published_at_source="feed",
        language="en",
        summary="Summary text",
        matched_in=["title"],
        body_indexed=False,
        score=0.03,
    )


def test_normalize_title_and_cosine_similarity():
    assert normalize_title("  EU Summit: Energy Plan! ") == "eu summit energy plan"
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert cosine_similarity([], []) == 0.0


def test_percentile_edge_cases():
    assert percentile([], 50) == 0.0
    assert percentile([42.0], 95) == 42.0
    assert percentile([10.0, 20.0, 30.0, 40.0], 50) == pytest.approx(25.0)
    assert percentile([10.0, 20.0, 30.0, 40.0], 95) == pytest.approx(38.5)
    with pytest.raises(ValueError):
        percentile([1.0], 101)


def test_compute_duplicate_rate_title_and_embedding():
    r1 = _make_result("Central bank holds rates steady", "bbc")
    r2 = _make_result("Central bank holds rates steady!", "reuters")
    r3 = _make_result("Parliament debates budget", "dw")
    r4 = _make_result("Lawmakers argue over spending bill", "france24")

    # r2 duplicates r1 by normalized title -> 1 duplicate out of 4
    assert compute_duplicate_rate([r1, r2, r3, r4], k=10) == pytest.approx(0.25)

    # With embeddings showing r4 is >= 0.92 cosine similar to r3 -> 2 duplicates out of 4
    embeddings = {
        r1.id: [1.0, 0.0, 0.0],
        r2.id: [0.0, 1.0, 0.0],
        r3.id: [0.0, 0.0, 1.0],
        r4.id: [0.0, 0.05, 0.998],
    }
    assert compute_duplicate_rate([r1, r2, r3, r4], k=10, embeddings=embeddings) == pytest.approx(0.5)


def test_compute_top_publisher_share():
    assert compute_top_publisher_share([]) == 0.0
    results = [
        _make_result("A", "bbc"),
        _make_result("B", "bbc"),
        _make_result("C", "bbc"),
        _make_result("D", "dw"),
    ]
    assert compute_top_publisher_share(results, k=10) == pytest.approx(0.75)


def test_compute_label_free_metrics_aggregation():
    ref_time = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    q1_results = [
        _make_result("Story One", "bbc", ref_time - timedelta(hours=2)),
        _make_result("Story One", "dw", ref_time - timedelta(hours=4)),
        _make_result("Story Two", "bbc", ref_time - timedelta(hours=6)),
    ]
    q2_results = []  # zero-result query
    q3_results = [
        _make_result("Fresh Story", "france24", ref_time - timedelta(hours=1)),
    ]

    runs = [
        QueryRunRecord(query_id="q1", freshness="normal", results=q1_results, latency_ms=10.0),
        QueryRunRecord(query_id="q2", freshness="normal", results=q2_results, latency_ms=20.0),
        QueryRunRecord(query_id="q3", freshness="high", results=q3_results, latency_ms=30.0),
    ]

    metrics = compute_label_free_metrics("hybrid", runs, reference_time=ref_time)
    assert metrics.config_name == "hybrid"
    assert metrics.query_count == 3
    assert metrics.zero_result_rate == pytest.approx(1.0 / 3.0)
    # q1 dup rate = 1/3, q3 dup rate = 0 -> mean = 1/6
    assert metrics.duplicate_rate_top10 == pytest.approx((1.0 / 3.0 + 0.0) / 2.0)
    # q1 top pub share = 2/3, q3 top pub share = 1.0 -> mean = 5/6
    assert metrics.top_publisher_share == pytest.approx((2.0 / 3.0 + 1.0) / 2.0)
    # ages: [2, 4, 6, 1] -> sorted [1, 2, 4, 6] -> median 3.0
    assert metrics.median_result_age_hours == pytest.approx(3.0)
    assert metrics.median_age_by_freshness == {"high": pytest.approx(1.0), "normal": pytest.approx(4.0)}
    assert metrics.latency_p50_ms == pytest.approx(20.0)
    assert metrics.latency_p95_ms == pytest.approx(29.0)
