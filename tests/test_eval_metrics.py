import math
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from newsearch.eval.metrics import (
    QueryRunRecord,
    compute_dcg,
    compute_duplicate_rate,
    compute_label_free_metrics,
    compute_labelled_metrics,
    compute_ndcg_at_k,
    compute_per_language_labelled_metrics,
    compute_precision_at_k,
    compute_recall_at_k,
    compute_top_publisher_share,
    cosine_similarity,
    normalize_title,
    percentile,
)
from newsearch.eval.queries import EvalQuery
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


def test_ndcg_precision_and_recall_at_k():
    d1, d2, d3, d4, unjudged = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    grades = {
        d1: 2,
        d2: 1,
        d3: 0,
        d4: 2,
    }

    # Ideal order puts both grade-2 docs first, then grade-1: [2, 2, 1]
    ideal_order = [d1, d4, d2, d3]
    assert compute_ndcg_at_k(ideal_order, grades, k=10) == pytest.approx(1.0)

    # Suboptimal order: unjudged (0), grade-1, grade-2, grade-0
    suboptimal = [unjudged, d2, d1]
    expected_dcg = (1 / math.log2(3)) + (3 / math.log2(4))
    expected_idcg = (3 / math.log2(2)) + (3 / math.log2(3)) + (1 / math.log2(4))
    assert compute_ndcg_at_k(suboptimal, grades, k=10) == pytest.approx(expected_dcg / expected_idcg)

    # P@5: binary relevant (grade >= 1) -> d2 and d1 are relevant out of 5 slots
    assert compute_precision_at_k(suboptimal, grades, k=5) == pytest.approx(2 / 5)
    assert compute_precision_at_k([], grades, k=5) == pytest.approx(0.0)

    # Recall@10: pooled relevant set is {d1, d2, d4} (3 docs); 2 retrieved in suboptimal
    assert compute_recall_at_k(suboptimal, grades, k=10) == pytest.approx(2 / 3)
    assert compute_recall_at_k(ideal_order, grades, k=10) == pytest.approx(1.0)
    assert compute_recall_at_k([d1], {d3: 0}, k=10) == pytest.approx(0.0)


def test_compute_labelled_and_per_language_indicative_metrics():
    en_1, en_2 = uuid4(), uuid4()
    fr_1, fr_2 = uuid4(), uuid4()

    queries = [
        EvalQuery(id="q_en", q="central bank", category="entity", language="en"),
        EvalQuery(id="q_fr", q="banque centrale", category="fr", language="fr"),
    ]
    grades_by_query = {
        "q_en": {en_1: 2, en_2: 0},
        "q_fr": {fr_1: 1, fr_2: 2},
    }

    runs_by_config = {
        "hybrid": [
            QueryRunRecord(query_id="q_en", results=[_make_result("EN1")], latency_ms=5.0),
            QueryRunRecord(query_id="q_fr", results=[_make_result("FR1")], latency_ms=5.0),
        ],
    }
    # Override generated UUIDs on results to match judged IDs
    runs_by_config["hybrid"][0].results[0].id = en_1
    runs_by_config["hybrid"][1].results[0].id = fr_2

    agg = compute_labelled_metrics("hybrid", runs_by_config["hybrid"], grades_by_query)
    assert agg.query_count == 2
    assert agg.ndcg_at_10 == pytest.approx(1.0 * 0.5 + (3 / (3 + 1 / math.log2(3))) * 0.5)
    assert agg.precision_at_5 == pytest.approx(0.2)
    assert agg.recall_at_10 == pytest.approx((1.0 + 0.5) / 2.0)

    per_lang = compute_per_language_labelled_metrics(runs_by_config, queries, grades_by_query)
    assert set(per_lang.keys()) == {"en", "fr"}
    assert per_lang["en"].indicative_only is True
    assert per_lang["en"].query_count == 1
    assert per_lang["en"].metrics_by_config["hybrid"].ndcg_at_10 == pytest.approx(1.0)
    assert per_lang["fr"].indicative_only is True
    assert per_lang["fr"].metrics_by_config["hybrid"].recall_at_10 == pytest.approx(0.5)
