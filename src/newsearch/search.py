from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Literal

import psycopg
from pgvector.psycopg import register_vector

from newsearch.embeddings import embed_query
from newsearch.ingest.poller import truncate_summary
from newsearch.lang import ts_config_for_language
from newsearch.schema import SearchResponse, SearchResult, SearchResultSource


def _build_filter_clauses(
    *,
    lang: str | None,
    sources: list[str] | None,
    date_from: datetime | None,
    date_to: datetime | None,
    as_of: datetime | None = None,
) -> tuple[str, dict[str, Any]]:
    clauses: list[str] = ["a.duplicate_of IS NULL"]
    params: dict[str, Any] = {}

    if lang:
        clauses.append("a.language = %(lang)s")
        params["lang"] = lang.strip().lower()
    if sources:
        clauses.append("a.source_id = ANY(%(sources)s)")
        params["sources"] = sources
    if date_from is not None:
        clauses.append("a.published_at >= %(date_from)s")
        params["date_from"] = date_from
    if date_to is not None:
        clauses.append("a.published_at <= %(date_to)s")
        params["date_to"] = date_to
    if as_of is not None:
        clauses.append("a.indexed_at <= %(as_of)s")
        params["as_of"] = as_of

    return " AND ".join(clauses), params


SearchMode = Literal["hybrid", "lexical", "semantic"]


def search_articles(
    conn: psycopg.Connection,
    model,
    q: str,
    *,
    lang: str | None = None,
    sources: list[str] | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    limit: int = 10,
    offset: int = 0,
    mode: SearchMode = "hybrid",
    as_of: datetime | None = None,
) -> SearchResponse:
    """Run lexical, semantic, or hybrid RRF search, optionally frozen at as_of (D17, D19, D22, D23)."""
    if mode not in ("hybrid", "lexical", "semantic"):
        raise ValueError(f"Unsupported search mode: {mode!r}")

    start = time.perf_counter()
    register_vector(conn)

    q_clean = q.strip()
    q_vec = embed_query(model, q_clean) if mode in ("hybrid", "semantic") else None

    where_sql, filter_params = _build_filter_clauses(
        lang=lang,
        sources=sources,
        date_from=date_from,
        date_to=date_to,
        as_of=as_of,
    )

    if lang:
        ts_cfg = ts_config_for_language(lang)
        lex_query_expr = f"websearch_to_tsquery('{ts_cfg}'::regconfig, %(q)s)"
    else:
        lex_query_expr = (
            "(websearch_to_tsquery('english'::regconfig, %(q)s)"
            " || websearch_to_tsquery('french'::regconfig, %(q)s)"
            " || websearch_to_tsquery('german'::regconfig, %(q)s)"
            " || websearch_to_tsquery('simple'::regconfig, %(q)s))"
        )

    if mode in ("hybrid", "lexical"):
        lexical_raw_sql = f"""
        SELECT
            a.article_id,
            ts_rank(a.tsv, lq.query) AS lex_score,
            a.published_at
        FROM articles a
        CROSS JOIN lex_q lq
        WHERE {where_sql}
          AND a.tsv @@ lq.query
        ORDER BY lex_score DESC, a.published_at DESC
        LIMIT 100
        """
    else:
        lexical_raw_sql = """
        SELECT
            NULL::uuid AS article_id,
            NULL::double precision AS lex_score,
            NULL::timestamptz AS published_at
        WHERE false
        """

    if mode in ("hybrid", "semantic"):
        semantic_raw_sql = f"""
        SELECT
            a.article_id,
            (e.embedding <=> %(q_vec)s::vector) AS cosine_dist
        FROM articles a
        JOIN article_embeddings_e5s e ON e.article_id = a.article_id
        WHERE {where_sql}
        ORDER BY cosine_dist ASC
        LIMIT 100
        """
    else:
        semantic_raw_sql = """
        SELECT
            NULL::uuid AS article_id,
            NULL::double precision AS cosine_dist
        WHERE false
        """

    as_of_clause = "WHERE indexed_at <= %(as_of)s" if as_of is not None else ""

    sql = f"""
    WITH lex_q AS (
        SELECT {lex_query_expr} AS query
    ),
    lexical_raw AS (
        {lexical_raw_sql}
    ),
    lexical AS (
        SELECT
            article_id,
            ROW_NUMBER() OVER (ORDER BY lex_score DESC, published_at DESC) AS lex_rank
        FROM lexical_raw
    ),
    semantic_raw AS (
        {semantic_raw_sql}
    ),
    semantic AS (
        SELECT
            article_id,
            ROW_NUMBER() OVER (ORDER BY cosine_dist ASC) AS sem_rank
        FROM semantic_raw
    ),
    counts AS (
        SELECT
            (SELECT count(*) FROM lexical)::int AS candidates_lexical,
            (SELECT count(*) FROM semantic)::int AS candidates_semantic,
            (SELECT max(indexed_at) FROM articles {as_of_clause}) AS index_as_of
    ),
    fused AS (
        SELECT
            COALESCE(l.article_id, s.article_id) AS article_id,
            l.lex_rank::int AS lex_rank,
            s.sem_rank::int AS sem_rank,
            (
                COALESCE(1.0 / (60.0 + l.lex_rank), 0.0)
                + COALESCE(1.0 / (60.0 + s.sem_rank), 0.0)
            )::double precision AS rrf_score
        FROM lexical l
        FULL OUTER JOIN semantic s ON l.article_id = s.article_id
    )
    SELECT
        a.article_id,
        a.title,
        a.url,
        a.source_id,
        src.name AS source_name,
        a.published_at,
        a.published_at_source,
        a.language,
        a.summary,
        a.body IS NOT NULL AS body_indexed,
        f.rrf_score,
        f.lex_rank,
        f.sem_rank,
        (f.lex_rank IS NOT NULL AND to_tsvector(a.ts_config, a.title) @@ lq.query) AS matched_title,
        (f.lex_rank IS NOT NULL AND to_tsvector(a.ts_config, COALESCE(a.summary, '')) @@ lq.query) AS matched_summary,
        (f.lex_rank IS NOT NULL AND a.body IS NOT NULL AND to_tsvector(a.ts_config, a.body) @@ lq.query) AS matched_body,
        c.candidates_lexical,
        c.candidates_semantic,
        c.index_as_of
    FROM counts c
    LEFT JOIN fused f ON true
    LEFT JOIN articles a ON a.article_id = f.article_id
    LEFT JOIN sources src ON src.source_id = a.source_id
    CROSS JOIN lex_q lq
    ORDER BY f.rrf_score DESC NULLS LAST, a.published_at DESC NULLS LAST
    LIMIT %(limit)s OFFSET %(offset)s
    """

    query_params: dict[str, Any] = {
        **filter_params,
        "q": q_clean,
        "limit": limit,
        "offset": offset,
    }
    if q_vec is not None:
        query_params["q_vec"] = q_vec

    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
            cur.execute(sql, query_params)
            rows = cur.fetchall()

    candidates_lexical = 0
    candidates_semantic = 0
    index_as_of: datetime | None = None
    results: list[SearchResult] = []

    for row in rows:
        (
            article_id,
            title,
            url,
            source_id,
            source_name,
            published_at,
            published_at_source,
            language,
            summary,
            body_indexed,
            rrf_score,
            lex_rank,
            sem_rank,
            matched_title,
            matched_summary,
            matched_body,
            c_lex,
            c_sem,
            idx_as_of,
        ) = row

        candidates_lexical = c_lex
        candidates_semantic = c_sem
        index_as_of = idx_as_of

        if article_id is None:
            continue

        matched_in: list[str] = []
        if matched_title:
            matched_in.append("title")
        if matched_summary:
            matched_in.append("summary")
        if matched_body:
            matched_in.append("body")
        if sem_rank is not None:
            matched_in.append("semantic")

        results.append(
            SearchResult(
                id=article_id,
                title=title,
                url=url,
                source=SearchResultSource(id=source_id, name=source_name),
                published_at=published_at,
                published_at_source=published_at_source,
                language=language,
                summary=truncate_summary(summary, max_chars=300),
                matched_in=matched_in,
                body_indexed=bool(body_indexed),
                score=float(rrf_score),
                lexical_rank=lex_rank,
                semantic_rank=sem_rank,
            )
        )

    took_ms = int((time.perf_counter() - start) * 1000)

    return SearchResponse(
        query=q_clean,
        applied_params={
            "lang": lang,
            "sources": sources,
            "from": date_from.isoformat() if date_from else None,
            "to": date_to.isoformat() if date_to else None,
            "limit": limit,
            "offset": offset,
        },
        results=results,
        candidates_lexical=candidates_lexical,
        candidates_semantic=candidates_semantic,
        index_as_of=index_as_of,
        took_ms=took_ms,
    )
