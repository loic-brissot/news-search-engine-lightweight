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
from newsearch.eval.harness import format_report_table, main as harness_main, run_evaluation
from newsearch.eval.label import LabelsFile, RelevanceLabel, save_labels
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
    assert set(report.configs) == {"lexical", "semantic", "hybrid", "hybrid_no_body"}
    assert all(call_as_of == as_of for _, call_as_of in seen_calls)
    assert len(runs["hybrid"]) == 2
    assert len(runs["hybrid_no_body"]) == 2
    assert report.metrics["lexical"].zero_result_rate == pytest.approx(0.5)
    assert report.metrics["hybrid"].zero_result_rate == pytest.approx(0.0)

    table = format_report_table(report)
    assert "lexical" in table
    assert "semantic" in table
    assert "hybrid" in table
    assert "hybrid_no_body" in table
    assert "Dup@10" in table


def test_run_evaluation_with_labels_and_indicative_language_breakdown(monkeypatch):
    as_of = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    en_best, en_ok = uuid4(), uuid4()
    fr_best = uuid4()

    def _res(aid, title: str, lang: str) -> SearchResult:
        return SearchResult(
            id=aid,
            title=title,
            url=f"https://www.bbc.com/news/{aid}",
            source=SearchResultSource(id="bbc", name="BBC News"),
            published_at=as_of - timedelta(hours=2),
            published_at_source="feed",
            language=lang,
            summary="Summary",
            matched_in=["title"],
            body_indexed=True,
            score=0.03,
        )

    def fake_search_articles(conn, model, q, **kwargs):
        mode = kwargs["mode"]
        if "bank" in q:
            if mode == "hybrid":
                results = [_res(en_best, "ECB rate", "en"), _res(en_ok, "Bank note", "en")]
            elif mode == "hybrid_no_body":
                results = [_res(en_ok, "Bank note", "en")]
            else:
                results = [_res(en_ok, "Bank note", "en")]
        else:
            results = [_res(fr_best, "Climat", "fr")] if mode in ("hybrid", "semantic") else []
        return SearchResponse(
            query=q,
            applied_params={},
            results=results,
            candidates_lexical=len(results),
            candidates_semantic=len(results),
            index_as_of=as_of,
            took_ms=4,
        )

    monkeypatch.setattr("newsearch.eval.harness.search_articles", fake_search_articles)

    queries = [
        EvalQuery(id="q_en", q="central bank", category="entity", language="en"),
        EvalQuery(id="q_fr", q="climat", category="fr", language="fr"),
    ]
    labels_file = LabelsFile(
        as_of=as_of,
        pool_top_k=5,
        labels=[
            RelevanceLabel(
                query_id="q_en",
                article_id=en_best,
                grade=2,
                title="ECB rate",
                source_id="bbc",
                source_name="BBC News",
                labelled_at=as_of,
            ),
            RelevanceLabel(
                query_id="q_en",
                article_id=en_ok,
                grade=1,
                title="Bank note",
                source_id="bbc",
                source_name="BBC News",
                labelled_at=as_of,
            ),
            RelevanceLabel(
                query_id="q_fr",
                article_id=fr_best,
                grade=2,
                title="Climat",
                source_id="france24",
                source_name="France 24",
                labelled_at=as_of,
            ),
        ],
    )

    report, _ = run_evaluation(None, None, queries, labels_file=labels_file)  # type: ignore[arg-type]
    assert report.as_of == as_of
    assert report.labelled_metrics is not None
    assert set(report.labelled_metrics.keys()) == {"lexical", "semantic", "hybrid", "hybrid_no_body"}
    assert report.labelled_metrics["hybrid"].ndcg_at_10 == pytest.approx(1.0)
    assert report.labelled_metrics["hybrid"].recall_at_10 == pytest.approx(1.0)
    assert report.labelled_metrics["hybrid_no_body"].ndcg_at_10 < report.labelled_metrics["hybrid"].ndcg_at_10

    assert report.per_language_indicative is not None
    assert set(report.per_language_indicative.keys()) == {"en", "fr"}
    assert report.per_language_indicative["en"].indicative_only is True
    assert report.per_language_indicative["fr"].indicative_only is True

    table = format_report_table(report)
    assert "Labelled Ranking Quality" in table
    assert "nDCG@10" in table
    assert "Recall@10" in table
    assert "INDICATIVE ONLY" in table


def test_harness_cli_with_labels_outputs_report_and_json(monkeypatch, tmp_path: Path, capsys):
    as_of = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    doc_id = uuid4()

    queries_path = tmp_path / "queries.yaml"
    queries_path.write_text(
        """
queries:
  - id: q1
    q: "energy grid"
    category: topic
    language: en
    freshness: normal
""".strip(),
        encoding="utf-8",
    )

    labels_path = tmp_path / "labels.json"
    save_labels(
        labels_path,
        LabelsFile(
            as_of=as_of,
            pool_top_k=5,
            labels=[
                RelevanceLabel(
                    query_id="q1",
                    article_id=doc_id,
                    grade=2,
                    title="Grid upgrade",
                    source_id="bbc",
                    source_name="BBC News",
                    labelled_at=as_of,
                )
            ],
        ),
    )
    out_path = tmp_path / "report.json"

    class _DummyConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("newsearch.eval.harness.get_connection", lambda *a, **kw: _DummyConn())
    monkeypatch.setattr("newsearch.eval.harness.load_embedding_model", lambda *a, **kw: _DeterministicEmbedder())
    monkeypatch.setattr(
        "newsearch.eval.harness.search_articles",
        lambda conn, model, q, **kwargs: SearchResponse(
            query=q,
            applied_params={},
            results=[
                SearchResult(
                    id=doc_id,
                    title="Grid upgrade",
                    url="https://www.bbc.com/news/1",
                    source=SearchResultSource(id="bbc", name="BBC News"),
                    published_at=as_of - timedelta(hours=1),
                    published_at_source="feed",
                    language="en",
                    summary="Summary",
                    matched_in=["title"],
                    body_indexed=True,
                    score=0.03,
                )
            ],
            candidates_lexical=1,
            candidates_semantic=1,
            index_as_of=as_of,
            took_ms=3,
        ),
    )

    rc = harness_main([
        "--queries",
        str(queries_path),
        "--labels",
        str(labels_path),
        "--output",
        str(out_path),
    ])
    assert rc == 0

    captured = capsys.readouterr().out
    assert "Labelled Ranking Quality" in captured
    assert "hybrid_no_body" in captured
    assert "INDICATIVE ONLY" in captured

    saved = json.loads(out_path.read_text(encoding="utf-8"))
    assert saved["query_count"] == 1
    assert set(saved["configs"]) == {"lexical", "semantic", "hybrid", "hybrid_no_body"}
    assert saved["labelled_metrics"]["hybrid"]["ndcg_at_10"] == pytest.approx(1.0)
    assert saved["per_language_indicative"]["en"]["indicative_only"] is True


def test_hybrid_no_body_excludes_body_text_ablation(monkeypatch):
    executed_sql: list[str] = []

    class _FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            executed_sql.append(sql)

        def fetchall(self):
            return []

    class _FakeTx:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeConn:
        def transaction(self):
            return _FakeTx()

        def cursor(self):
            return _FakeCursor()

    monkeypatch.setattr("newsearch.search.register_vector", lambda conn: None)
    embedder = _DeterministicEmbedder()

    search_articles(_FakeConn(), embedder, "energy", mode="hybrid_no_body")  # type: ignore[arg-type]
    search_sql = executed_sql[-1]
    assert "setweight(to_tsvector(a.ts_config, a.title), 'A')" in search_sql
    assert "setweight(to_tsvector(a.ts_config, COALESCE(a.summary, '')), 'B')" in search_sql
    assert "a.tsv" not in search_sql
    assert "to_tsvector(a.ts_config, a.body)" not in search_sql
    assert "false AS matched_body" in search_sql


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

        # With as_of=t_cutoff: only old_id visible in lexical, semantic, hybrid, and hybrid_no_body
        for mode in ("lexical", "semantic", "hybrid", "hybrid_no_body"):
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
