from __future__ import annotations

import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from newsearch.api import (
    app,
    fetch_article_detail,
    fetch_sources_coverage,
)
from newsearch.config import load_sources_config, sync_sources
from newsearch.embeddings import EMBEDDING_DIM
from newsearch.migrations import run_migrations
from newsearch.schema import (
    ArticleDetail,
    FeedItemRecord,
    SearchResponse,
    SearchResult,
)
from newsearch.search import (
    CandidateItem,
    apply_source_cap,
    collapse_near_duplicates,
    compute_recency_factor,
    compute_trust_factor,
    log_search_query,
    normalize_title,
    parse_query_operators,
    rerank_candidates,
    resolve_site_filters,
    search_articles,
)
from newsearch.settings import Settings
from newsearch.store import upsert_feed_item

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql://newsearch:newsearch@localhost:5432/newsearch",
)
MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"
CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "sources.yaml"


class DeterministicEmbedder:
    """Fast deterministic 384-dim embedder for unit and DB integration tests."""

    def encode(self, text: str, normalize_embeddings: bool = True):
        import numpy as np

        vec = np.zeros(EMBEDDING_DIM, dtype=np.float32)
        lowered = text.lower()
        for token in lowered.split():
            idx = hash(token) % EMBEDDING_DIM
            vec[idx] += 1.0
        if float(np.linalg.norm(vec)) == 0.0:
            vec[0] = 1.0
        if normalize_embeddings:
            vec = vec / np.linalg.norm(vec)
        return vec


def _make_candidate(
    *,
    article_id: UUID | None = None,
    title: str = "Sample Headline",
    url: str | None = None,
    source_id: str = "bbc",
    source_name: str = "BBC News",
    trust_weight: float = 0.8,
    published_at: datetime | None = None,
    published_at_source: str = "feed",
    language: str = "en",
    summary: str = "Short summary.",
    rrf_score: float = 0.03,
    lexical_rank: int | None = 1,
    semantic_rank: int | None = 1,
    embedding: list[float] | None = None,
) -> CandidateItem:
    aid = article_id or uuid4()
    pub = published_at or datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    return CandidateItem(
        article_id=aid,
        title=title,
        url=url or f"https://www.{source_id}.com/{aid}",
        source_id=source_id,
        source_name=source_name,
        trust_weight=trust_weight,
        published_at=pub,
        published_at_source=published_at_source,
        language=language,
        summary=summary,
        matched_in=["title", "semantic"],
        body_indexed=True,
        rrf_score=rrf_score,
        lexical_rank=lexical_rank,
        semantic_rank=semantic_rank,
        embedding=embedding,
    )


# ---------------------------------------------------------------------------
# AC #5: Operator parsing and conflict resolution
# ---------------------------------------------------------------------------


def test_parse_query_operators_strips_and_extracts():
    parsed = parse_query_operators(
        'site:bbc lang:EN after:2026-11-01 before:2026-12-01 "climate summit" -rumor'
    )
    assert parsed.clean_q == '"climate summit" -rumor'
    assert parsed.sites == ["bbc"]
    assert parsed.lang == "en"
    assert parsed.after == datetime(2026, 11, 1, 0, 0, 0, tzinfo=timezone.utc)
    assert parsed.before == datetime(2026, 12, 1, 23, 59, 59, 999999, tzinfo=timezone.utc)


def test_parse_query_operators_preserves_quoted_operators_and_invalid_dates():
    parsed = parse_query_operators('"site:bbc" after:not-a-date energy')
    assert parsed.clean_q == '"site:bbc" after:not-a-date energy'
    assert parsed.sites == []
    assert parsed.after is None


def test_resolve_site_filters_matches_id_and_hosts():
    fake_cur = MagicMock()
    fake_cur.fetchall.return_value = [
        ("bbc", ["www.bbc.com", "www.bbc.co.uk"]),
        ("guardian", ["www.theguardian.com"]),
    ]
    fake_conn = MagicMock()
    fake_conn.cursor.return_value.__enter__.return_value = fake_cur

    resolved = resolve_site_filters(
        fake_conn, ["bbc", "www.theguardian.com", "bbc.co.uk", "unknown.org"]
    )
    assert resolved == ["bbc", "guardian", "unknown.org"]


# ---------------------------------------------------------------------------
# AC #2: Recency & trust factors (D18)
# ---------------------------------------------------------------------------


def test_recency_factor_d18_formulas():
    assert compute_recency_factor(1000.0, "off") == 1.0

    # normal: half_life=48, floor=0.75
    assert compute_recency_factor(0.0, "normal") == pytest.approx(1.0)
    assert compute_recency_factor(48.0, "normal") == pytest.approx(0.875)
    assert compute_recency_factor(10000.0, "normal") == pytest.approx(0.75, abs=1e-6)

    # high: half_life=12, floor=0.4
    assert compute_recency_factor(0.0, "high") == pytest.approx(1.0)
    assert compute_recency_factor(12.0, "high") == pytest.approx(0.7)
    assert compute_recency_factor(10000.0, "high") == pytest.approx(0.4, abs=1e-6)


def test_trust_factor_bounded_0_9_to_1_0():
    assert compute_trust_factor(0.0) == pytest.approx(0.9)
    assert compute_trust_factor(0.5) == pytest.approx(0.95)
    assert compute_trust_factor(1.0) == pytest.approx(1.0)
    assert compute_trust_factor(-1.0) == pytest.approx(0.9)
    assert compute_trust_factor(2.5) == pytest.approx(1.0)
    assert compute_trust_factor(None) == pytest.approx(0.95)


def test_rerank_candidates_uses_median_age_for_discovered_dates():
    ref = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    c_old = _make_candidate(
        title="Old known",
        published_at=ref - timedelta(hours=48),
        published_at_source="feed",
        rrf_score=0.03,
        trust_weight=0.5,
    )
    c_med = _make_candidate(
        title="Med known",
        published_at=ref - timedelta(hours=24),
        published_at_source="jsonld",
        rrf_score=0.03,
        trust_weight=0.5,
    )
    c_disc = _make_candidate(
        title="Discovered only",
        published_at=ref,  # looks brand new, but published_at_source == 'discovered'
        published_at_source="discovered",
        rrf_score=0.03,
        trust_weight=0.5,
    )

    ranked = rerank_candidates([c_old, c_med, c_disc], freshness="high", reference_time=ref)
    by_title = {c.title: c for c in ranked}

    # Median of [48, 24] is 36h, so c_disc gets recency_factor at 36h, NOT 0h (1.0)
    expected_disc_recency = compute_recency_factor(36.0, "high")
    assert by_title["Discovered only"].recency_factor == pytest.approx(expected_disc_recency)
    assert by_title["Discovered only"].recency_factor < 1.0


# ---------------------------------------------------------------------------
# AC #3: Near-duplicate collapsing & per-publisher cap
# ---------------------------------------------------------------------------


def test_collapse_near_duplicates_by_cosine_and_normalized_title():
    v_base = [1.0, 0.0, 0.0, 0.0]
    # cos(v_base, v_near) = 0.96 / sqrt(0.96^2 + 0.28^2) = 0.96 >= 0.92
    v_near = [0.96, 0.28, 0.0, 0.0]
    v_diff = [0.0, 1.0, 0.0, 0.0]

    c1 = _make_candidate(
        title="EU Agrees New AI Rules!",
        source_id="bbc",
        embedding=v_base,
        rrf_score=0.04,
    )
    c2 = _make_candidate(
        title="Different Headline Entirely",
        source_id="guardian",
        embedding=v_near,
        rrf_score=0.035,
    )
    c3 = _make_candidate(
        title="eu agrees new ai rules",
        source_id="dw",
        embedding=v_diff,
        rrf_score=0.03,
    )
    c4 = _make_candidate(
        title="Unrelated Sports Story",
        source_id="npr",
        embedding=v_diff,
        rrf_score=0.025,
    )

    collapsed = collapse_near_duplicates([c1, c2, c3, c4], cosine_threshold=0.92)
    assert [c.title for c in collapsed] == ["EU Agrees New AI Rules!", "Unrelated Sports Story"]
    assert len(collapsed[0].also_reported_by) == 2
    assert collapsed[0].also_reported_by[0].source == "guardian"
    assert collapsed[0].also_reported_by[0].similarity >= 0.92
    assert collapsed[0].also_reported_by[1].source == "dw"


def test_collapse_near_duplicates_accepts_pgvector_vector():
    from pgvector import Vector

    c1 = _make_candidate(
        title="ECB holds rates steady",
        source_id="bbc",
        embedding=Vector([1.0, 0.0, 0.0, 0.0]),
        rrf_score=0.04,
    )
    c2 = _make_candidate(
        title="Central bank keeps rates unchanged",
        source_id="guardian",
        embedding=Vector([0.96, 0.28, 0.0, 0.0]),
        rrf_score=0.035,
    )

    collapsed = collapse_near_duplicates([c1, c2], cosine_threshold=0.92)
    assert len(collapsed) == 1
    assert len(collapsed[0].also_reported_by) == 1
    assert collapsed[0].also_reported_by[0].source == "guardian"
    assert collapsed[0].also_reported_by[0].similarity >= 0.92


def test_apply_source_cap_max_3_per_page_unless_unfillable():
    # 5 BBC + 4 Guardian + 2 DW + 2 NPR = 13 items
    cands = (
        [_make_candidate(title=f"BBC {i}", source_id="bbc", rrf_score=0.05 - i * 0.001) for i in range(5)]
        + [_make_candidate(title=f"G {i}", source_id="guardian", rrf_score=0.04 - i * 0.001) for i in range(4)]
        + [_make_candidate(title=f"DW {i}", source_id="dw", rrf_score=0.03 - i * 0.001) for i in range(2)]
        + [_make_candidate(title=f"NPR {i}", source_id="npr", rrf_score=0.02 - i * 0.001) for i in range(2)]
    )

    page1 = apply_source_cap(cands, max_per_source=3, limit=10, offset=0)
    assert len(page1) == 10
    counts: dict[str, int] = {}
    for cand, demoted in page1:
        counts[cand.source_id] = counts.get(cand.source_id, 0) + 1
        assert demoted is False
    assert all(cnt <= 3 for cnt in counts.values())

    # When only 5 BBC articles exist and limit=5, page cannot be filled without exceeding 3
    bbc_only = cands[:5]
    filled = apply_source_cap(bbc_only, max_per_source=3, limit=5, offset=0)
    assert len(filled) == 5
    assert [demoted for _, demoted in filled] == [False, False, False, True, True]


# ---------------------------------------------------------------------------
# AC #4, #5, #6, #7, #8: FastAPI endpoint & schema tests (mocked DB)
# ---------------------------------------------------------------------------


def test_schema_never_exposes_body():
    assert "body" not in SearchResult.model_fields
    assert "body_text" not in SearchResult.model_fields
    assert "body" not in ArticleDetail.model_fields
    assert "body_text" not in ArticleDetail.model_fields


def test_api_search_explain_operators_and_logging(monkeypatch):
    fake_conn = MagicMock()
    fake_conn.__enter__.return_value = fake_conn
    fake_conn.__exit__.return_value = False

    monkeypatch.setattr("newsearch.api.get_connection", lambda _url: fake_conn)
    app.state.settings = Settings(database_url="postgresql://unused")
    app.state.model = DeterministicEmbedder()

    captured_kwargs: dict = {}

    def fake_search_articles(conn, model, q, **kwargs):
        captured_kwargs["q"] = q
        captured_kwargs.update(kwargs)
        return SearchResponse(
            query="airbus",
            applied_params={
                "lang": "fr",
                "sources": ["bbc"],
                "from": None,
                "to": None,
                "freshness": kwargs["freshness"],
                "limit": kwargs["limit"],
                "offset": kwargs["offset"],
                "explain": kwargs["explain"],
            },
            results=[],
            candidates_lexical=0,
            candidates_semantic=0,
            index_as_of=None,
            took_ms=1,
        )

    monkeypatch.setattr("newsearch.api.search_articles", fake_search_articles)

    client = TestClient(app, raise_server_exceptions=True)
    resp = client.get(
        "/search",
        params={
            "q": "site:guardian lang:de airbus",
            "lang": "fr",
            "sources": ["bbc"],
            "freshness": "high",
            "explain": "true",
        },
    )
    assert resp.status_code == 200
    assert captured_kwargs["lang"] == "fr"
    assert captured_kwargs["sources"] == ["bbc"]
    assert captured_kwargs["freshness"] == "high"
    assert captured_kwargs["explain"] is True
    assert captured_kwargs["log_query"] is True


def test_api_articles_follows_duplicate_of_and_404(monkeypatch):
    dup_id = uuid4()
    surv_id = uuid4()
    now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    fake_cur = MagicMock()
    fake_cur.fetchone.side_effect = [
        # First hop: dup_id points to surv_id
        (dup_id, surv_id, "Dup", "https://ex.com/dup", None, "bbc", "BBC", now, "feed", "en", "detected", "sum", "pending", False, now, now),
        # Second hop: surv_id has duplicate_of=None
        (surv_id, None, "Survivor", "https://ex.com/surv", "https://ex.com/surv", "bbc", "BBC", now, "jsonld", "en", "detected", "S" * 350, "fetched", True, now, now),
    ]
    fake_conn = MagicMock()
    fake_conn.__enter__.return_value = fake_conn
    fake_conn.__exit__.return_value = False
    fake_conn.cursor.return_value.__enter__.return_value = fake_cur

    monkeypatch.setattr("newsearch.api.get_connection", lambda _url: fake_conn)
    app.state.settings = Settings(database_url="postgresql://unused")

    client = TestClient(app, raise_server_exceptions=True)
    resp = client.get(f"/articles/{dup_id}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["id"] == str(surv_id)
    assert data["title"] == "Survivor"
    assert len(data["summary"]) <= 300
    assert "body" not in data

    # Missing article -> 404
    fake_cur.fetchone.side_effect = [None]
    resp404 = client.get(f"/articles/{uuid4()}")
    assert resp404.status_code == 404


def test_api_sources_and_health(monkeypatch):
    now = datetime.now(timezone.utc)
    fake_cur = MagicMock()
    # Health executes 2 queries; sources executes 2 queries
    fake_cur.fetchone.side_effect = [
        (3,),  # enabled_sources
        (now - timedelta(seconds=42),),  # last_successful_poll_at
    ]
    fake_cur.fetchall.side_effect = [
        [
            ("bbc", "BBC News", "https://www.bbc.com", "GB", True, True, False, 0.9, [{"language": "en"}], now, 10, 8, now),
        ],
        [
            ("bbc", "fetched", 8),
            ("bbc", "pending", 2),
        ],
    ]
    fake_conn = MagicMock()
    fake_conn.__enter__.return_value = fake_conn
    fake_conn.__exit__.return_value = False
    fake_conn.cursor.return_value.__enter__.return_value = fake_cur

    monkeypatch.setattr("newsearch.api.get_connection", lambda _url: fake_conn)
    app.state.settings = Settings(database_url="postgresql://unused")
    app.state.model = DeterministicEmbedder()

    client = TestClient(app, raise_server_exceptions=True)
    h = client.get("/health")
    assert h.status_code == 200
    h_json = h.json()
    assert h_json["status"] == "ok"
    assert h_json["enabled_sources"] == 3
    assert h_json["last_successful_poll_at"] is not None
    assert h_json["last_poll_age_seconds"] >= 40.0

    s = client.get("/sources")
    assert s.status_code == 200
    s_json = s.json()
    assert s_json["total_sources"] == 1
    assert s_json["total_articles"] == 10
    assert s_json["sources"][0]["body_coverage"] == pytest.approx(0.8)
    assert s_json["sources"][0]["languages"] == ["en"]


# ---------------------------------------------------------------------------
# Postgres integration tests (skipped automatically if Postgres unavailable)
# ---------------------------------------------------------------------------


@pytest.fixture
def db_conn():
    try:
        conn = psycopg.connect(TEST_DB_URL, connect_timeout=2)
    except Exception as exc:
        pytest.skip(f"Postgres not available at {TEST_DB_URL}: {exc}")

    try:
        run_migrations(conn, MIGRATIONS_DIR)
        sources_cfg = load_sources_config(CONFIG_PATH)
        sync_sources(conn, sources_cfg)
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("TRUNCATE query_log, fetch_jobs, article_embeddings_e5s, article_urls, articles, feed_polls CASCADE")
        yield conn
    finally:
        conn.close()


def test_rare_filter_returns_all_matches_despite_100_plus_other_articles_db(db_conn: psycopg.Connection):
    """AC #1: Rare filter (lang + source + date) returns all matches even when >100 other articles exist."""
    embedder = DeterministicEmbedder()
    base_time = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    # Insert 120 BBC English articles about climate summit
    for i in range(120):
        url = f"https://www.bbc.com/news/climate-{i}"
        aid = uuid4()
        item = FeedItemRecord(
            article_id=aid,
            source_id="bbc",
            url=url,
            aliases=[url],
            title=f"Global climate summit agreement {i}",
            summary="Leaders discuss climate targets and emissions.",
            feed_published_at=base_time - timedelta(minutes=i),
            feed_version=base_time - timedelta(minutes=i),
            feed_hash=f"bbc-hash-{i}",
            published_at=base_time - timedelta(minutes=i),
            published_at_source="feed",
            language="en",
            language_source="detected",
            ts_config="english",
            body_status="disabled_by_config",
            discovered_at=base_time,
        )
        upsert_feed_item(db_conn, item, embedder, indexed_at=base_time)

    # Insert 3 rare DW German articles in a narrow older window
    rare_time = base_time - timedelta(days=10)
    rare_ids: set[UUID] = set()
    for i in range(3):
        url = f"https://www.dw.com/de/klima-gipfel-{i}"
        aid = uuid4()
        rare_ids.add(aid)
        item = FeedItemRecord(
            article_id=aid,
            source_id="dw",
            url=url,
            aliases=[url],
            title=f"Klimagipfel Beschluss {i}",
            summary="Neue Regeln fuer erneuerbare Energie.",
            feed_published_at=rare_time + timedelta(minutes=i),
            feed_version=rare_time + timedelta(minutes=i),
            feed_hash=f"dw-hash-{i}",
            published_at=rare_time + timedelta(minutes=i),
            published_at_source="feed",
            language="de",
            language_source="detected",
            ts_config="german",
            body_status="disabled_by_config",
            discovered_at=base_time,
        )
        upsert_feed_item(db_conn, item, embedder, indexed_at=base_time)

    for mode in ("hybrid", "lexical", "semantic"):
        resp = search_articles(
            db_conn,
            embedder,
            "Klimagipfel",
            lang="de",
            sources=["dw"],
            date_from=rare_time - timedelta(hours=1),
            date_to=rare_time + timedelta(hours=1),
            limit=10,
            mode=mode,
            explain=True,
            log_query=True,
        )
        returned_ids = {r.id for r in resp.results}
        assert returned_ids == rare_ids
        assert all(r.explain is not None for r in resp.results)

    # Verify AC #8: query_log recorded without caller identifiers
    with db_conn.cursor() as cur:
        cur.execute("SELECT q, params, top_article_ids FROM query_log ORDER BY id DESC LIMIT 1")
        row = cur.fetchone()
    assert row is not None
    assert row[0] == "Klimagipfel"
    assert row[1]["lang"] == "de"
    assert row[1]["sources"] == ["dw"]
    assert len(row[2]) == 3


def test_operators_conflict_and_duplicate_of_db(db_conn: psycopg.Connection):
    """AC #5, #7: Operators stripped, explicit wins on conflict, /articles/{id} follows duplicate_of."""
    embedder = DeterministicEmbedder()
    now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    surv_id = uuid4()
    dup_id = uuid4()
    for aid, url, title in [
        (surv_id, "https://www.bbc.com/news/surv", "Airbus hydrogen plane"),
        (dup_id, "https://www.bbc.com/news/dup", "Airbus hydrogen plane"),
    ]:
        upsert_feed_item(
            db_conn,
            FeedItemRecord(
                article_id=aid,
                source_id="bbc",
                url=url,
                aliases=[url],
                title=title,
                summary="Aviation update.",
                feed_published_at=now,
                feed_version=now,
                feed_hash=f"h-{aid}",
                published_at=now,
                published_at_source="feed",
                language="en",
                language_source="detected",
                ts_config="english",
                body_status="disabled_by_config",
                discovered_at=now,
            ),
            embedder,
            indexed_at=now,
        )

    with db_conn.transaction():
        with db_conn.cursor() as cur:
            cur.execute(
                "UPDATE articles SET duplicate_of = %(surv)s WHERE article_id = %(dup)s",
                {"surv": surv_id, "dup": dup_id},
            )

    # Operator site:dw lang:de in q, but explicit sources=["bbc"], lang="en" win
    resp = search_articles(
        db_conn,
        embedder,
        "site:dw lang:de Airbus",
        lang="en",
        sources=["bbc"],
    )
    assert resp.query == "Airbus"
    assert resp.applied_params["lang"] == "en"
    assert resp.applied_params["sources"] == ["bbc"]
    assert [r.id for r in resp.results] == [surv_id]

    detail = fetch_article_detail(db_conn, dup_id)
    assert detail is not None
    assert detail.id == surv_id

    cov = fetch_sources_coverage(db_conn)
    bbc_cov = next(s for s in cov.sources if s.source_id == "bbc")
    assert bbc_cov.article_count == 1
