import hashlib
import json
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import numpy as np
import psycopg
import pytest

from newsearch.config import FeedConfig, SourceConfig, SourcesFileConfig, sync_sources
from newsearch.embeddings import EMBEDDING_DIM, embed_passage
from newsearch.eval.harness import format_report_table, run_evaluation
from newsearch.eval.queries import EvalQuery
from newsearch.migrations import run_migrations
from newsearch.schema import SearchResponse, SearchResult, SearchResultSource
from newsearch.search import search_articles

REPO_ROOT = Path(__file__).resolve().parent.parent
TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql://newsearch:newsearch@localhost:5432/newsearch",
)


class _DeterministicEmbedder:
    def encode(self, text: str, normalize_embeddings: bool = True) -> np.ndarray:
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        vals = np.array(
            [
                ((digest[i % len(digest)] + i) % 256) / 255.0 - 0.5
                for i in range(EMBEDDING_DIM)
            ],
            dtype=np.float32,
        )
        if normalize_embeddings:
            norm = math.sqrt(float(np.sum(vals * vals)))
            if norm > 0:
                vals = vals / norm
        return vals


def test_run_evaluation_unit_runs_all_configs_with_as_of(monkeypatch):
    seen_calls: list[tuple[str, datetime | None]] = []
    as_of = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    def fake_search_articles(conn, model, q, **kwargs):
        seen_calls.append((kwargs["mode"], kwargs["as_of"]))
        res = SearchResult(
            id=uuid4(),
            title=f"Result for {q}",
            url="https://www.bbc.com/news/1",
            source=SearchResultSource(id="bbc", name="BBC News"),
            published_at=as_of - timedelta(hours=3),
            published_at_source="feed",
            language="en",
            summary="Summary",
            matched_in=["title"],
            body_indexed=False,
            score=0.02,
        )
        return SearchResponse(
            query=q,
            applied_params={},
            results=[] if kwargs["mode"] == "lexical" and q == "miss" else [res],
            candidates_lexical=1,
            candidates_semantic=1,
            index_as_of=as_of,
            took_ms=5,
        )

    monkeypatch.setattr("newsearch.eval.harness.search_articles", fake_search_articles)

    queries = [
        EvalQuery(id="q1", q="energy", category="topic", language="en"),
        EvalQuery(id="q2", q="miss", category="entity", language="en"),
    ]
    report, runs = run_evaluation(None, None, queries, as_of=as_of)  # type: ignore[arg-type]

    assert report.as_of == as_of
    assert report.query_count == 2
    assert set(report.configs) == {"lexical", "semantic", "hybrid"}
    assert all(call_as_of == as_of for _, call_as_of in seen_calls)
    assert len(runs["hybrid"]) == 2
    assert report.metrics["lexical"].zero_result_rate == pytest.approx(0.5)
    assert report.metrics["hybrid"].zero_result_rate == pytest.approx(0.0)

    table = format_report_table(report)
    assert "lexical" in table
    assert "semantic" in table
    assert "hybrid" in table
    assert "Dup@10" in table


def test_eval_as_of_and_modes_against_postgres():
    try:
        conn = psycopg.connect(TEST_DB_URL)
    except psycopg.OperationalError as exc:
        pytest.skip(f"Postgres not available at {TEST_DB_URL}: {exc}")

    try:
        run_migrations(conn, REPO_ROOT / "migrations")
        with conn.cursor() as cur:
            cur.execute(
                "TRUNCATE TABLE query_log, rejected_items, feed_polls, fetch_jobs, "
                "article_embeddings_e5s, article_urls, articles, hosts, sources CASCADE"
            )
        conn.commit()

        source = SourceConfig(
            id="bbc",
            name="BBC News",
            homepage="https://www.bbc.com",
            country="GB",
            feeds=[
                FeedConfig(
                    url="https://feeds.bbci.co.uk/news/world/rss.xml",
                    language="en",
                    section="world",
                    poll_interval=600,
                )
            ],
            article_hosts=["www.bbc.com"],
        )
        sync_sources(conn, SourcesFileConfig(sources=[source]))
        embedder = _DeterministicEmbedder()

        t_before = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        t_cutoff = datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc)
        t_after = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

        old_id = uuid4()
        new_id = uuid4()
        for aid, title, idx_at in [
            (old_id, "Airbus announces new aircraft order", t_before),
            (new_id, "Airbus delivers record aircraft fleet", t_after),
        ]:
            vec = embed_passage(embedder, title, "Aerospace news")
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO articles (
                        article_id, source_id, url, title, summary,
                        published_at, published_at_source, language, language_source,
                        ts_config, tsv, discovered_at, indexed_at
                    ) VALUES (
                        %s, 'bbc', %s, %s, 'Aerospace news',
                        %s, 'feed', 'en', 'declared',
                        'english'::regconfig,
                        setweight(to_tsvector('english'::regconfig, %s), 'A'),
                        %s, %s
                    )
                    """,
                    (aid, f"https://www.bbc.com/news/{aid}", title, idx_at, title, idx_at, idx_at),
                )
                cur.execute(
                    """
                    INSERT INTO article_embeddings_e5s (article_id, model_id, embedding)
                    VALUES (%s, 'test', %s)
                    """,
                    (aid, vec),
                )
        conn.commit()

        # Without as_of: both articles visible
        full_resp = search_articles(conn, embedder, "Airbus aircraft", mode="hybrid")
        assert {r.id for r in full_resp.results} == {old_id, new_id}

        # With as_of=t_cutoff: only old_id visible in lexical, semantic, and hybrid
        for mode in ("lexical", "semantic", "hybrid"):
            frozen_resp = search_articles(
                conn,
                embedder if mode != "lexical" else None,
                "Airbus aircraft",
                mode=mode,  # type: ignore[arg-type]
                as_of=t_cutoff,
            )
            assert [r.id for r in frozen_resp.results] == [old_id]
            assert frozen_resp.index_as_of == t_before
    finally:
        conn.close()
