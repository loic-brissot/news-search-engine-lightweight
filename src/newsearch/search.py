from __future__ import annotations

import math
import re
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Literal, Sequence
from uuid import UUID

import psycopg
from pgvector.psycopg import register_vector
from psycopg.types.json import Jsonb

from newsearch.embeddings import embed_query
from newsearch.ingest.poller import truncate_summary
from newsearch.lang import ts_config_for_language
from newsearch.schema import (
    AlsoReportedBy,
    ExplainInfo,
    SearchResponse,
    SearchResult,
    SearchResultSource,
)

SearchMode = Literal["hybrid", "lexical", "semantic", "hybrid_no_body"]
FreshnessLevel = Literal["off", "normal", "high"]

FRESHNESS_PARAMS: dict[str, tuple[float, float]] = {
    "normal": (48.0, 0.75),
    "high": (12.0, 0.4),
}

_OPERATOR_TOKEN_RE = re.compile(r'"[^"]*"|\S+')
_OPERATOR_KV_RE = re.compile(r"^(site|lang|after|before):(.+)$", re.IGNORECASE)
_NON_WORD_RE = re.compile(r"[^\w\s]")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class ParsedQuery:
    """Result of stripping deterministic search operators from q (D22)."""

    clean_q: str
    sites: list[str] = field(default_factory=list)
    lang: str | None = None
    after: datetime | None = None
    before: datetime | None = None


def parse_query_operators(q: str) -> ParsedQuery:
    """Extract and strip site:, lang:, after:, before: operators from q (D22).

    Quoted phrases (e.g. "site:bbc") are left intact for websearch_to_tsquery.
    Invalid after:/before: dates are left intact rather than silently dropped.
    """
    sites: list[str] = []
    lang: str | None = None
    after: datetime | None = None
    before: datetime | None = None
    kept_tokens: list[str] = []

    for match in _OPERATOR_TOKEN_RE.finditer(q):
        token = match.group(0)
        if token.startswith('"') and token.endswith('"'):
            kept_tokens.append(token)
            continue

        op_match = _OPERATOR_KV_RE.match(token)
        if not op_match:
            kept_tokens.append(token)
            continue

        key = op_match.group(1).lower()
        val = op_match.group(2).strip()
        if not val:
            kept_tokens.append(token)
            continue

        if key == "site":
            site_val = val.lower()
            if site_val not in sites:
                sites.append(site_val)
        elif key == "lang":
            lang = val.lower()
        elif key == "after":
            try:
                d = date.fromisoformat(val)
                after = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=timezone.utc)
            except ValueError:
                kept_tokens.append(token)
        elif key == "before":
            try:
                d = date.fromisoformat(val)
                before = datetime(d.year, d.month, d.day, 23, 59, 59, 999999, tzinfo=timezone.utc)
            except ValueError:
                kept_tokens.append(token)

    clean_q = _WHITESPACE_RE.sub(" ", " ".join(kept_tokens)).strip()
    return ParsedQuery(
        clean_q=clean_q,
        sites=sites,
        lang=lang,
        after=after,
        before=before,
    )


def resolve_site_filters(conn: psycopg.Connection, site_values: Sequence[str]) -> list[str]:
    """Resolve site: values (source_id or host) to source_ids via the sources table."""
    if not site_values:
        return []

    with conn.cursor() as cur:
        cur.execute("SELECT source_id, article_hosts FROM sources")
        rows = cur.fetchall()

    by_id: dict[str, str] = {}
    by_host: dict[str, str] = {}
    for source_id, article_hosts in rows:
        by_id[source_id.lower()] = source_id
        for host in article_hosts or []:
            h = host.lower()
            by_host[h] = source_id
            if h.startswith("www."):
                by_host[h[4:]] = source_id

    resolved: list[str] = []
    for raw in site_values:
        val = raw.lower()
        match = by_id.get(val) or by_host.get(val) or by_host.get(f"www.{val}")
        target = match if match is not None else raw
        if target not in resolved:
            resolved.append(target)
    return resolved


def normalize_title(title: str) -> str:
    """Normalize a headline for exact near-duplicate comparison (D20)."""
    norm = unicodedata.normalize("NFKC", title).lower()
    norm = _NON_WORD_RE.sub("", norm)
    return _WHITESPACE_RE.sub(" ", norm).strip()


def _coerce_vector(vec: Sequence[float] | Any | None) -> Sequence[float] | None:
    """Convert pgvector.Vector (to_list) or numpy.ndarray (tolist) to a Python sequence."""
    if vec is None:
        return None
    if hasattr(vec, "to_list"):
        return vec.to_list()
    if hasattr(vec, "tolist"):
        return vec.tolist()
    return vec


def cosine_similarity(vec_a: Sequence[float] | Any | None, vec_b: Sequence[float] | Any | None) -> float | None:
    """Compute cosine similarity between two vectors, returning None if either is missing."""
    vec_a = _coerce_vector(vec_a)
    vec_b = _coerce_vector(vec_b)
    if vec_a is None or vec_b is None:
        return None
    if len(vec_a) != len(vec_b) or len(vec_a) == 0:
        return None
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for a, b in zip(vec_a, vec_b):
        fa = float(a)
        fb = float(b)
        dot += fa * fb
        norm_a += fa * fa
        norm_b += fb * fb
    if norm_a <= 0.0 or norm_b <= 0.0:
        return None
    sim = dot / (math.sqrt(norm_a) * math.sqrt(norm_b))
    return max(-1.0, min(1.0, sim))


def compute_recency_factor(age_hours: float, freshness: FreshnessLevel) -> float:
    """Compute D18 recency factor for freshness in {off, normal, high}."""
    if freshness == "off":
        return 1.0
    if freshness not in FRESHNESS_PARAMS:
        raise ValueError(f"Unsupported freshness level: {freshness!r}")
    half_life, floor = FRESHNESS_PARAMS[freshness]
    age = max(0.0, age_hours)
    return floor + (1.0 - floor) * (2.0 ** (-age / half_life))


def compute_trust_factor(trust_weight: float | None) -> float:
    """Compute D18 trust factor bounded strictly within [0.9, 1.0]."""
    w = 0.5 if trust_weight is None else float(trust_weight)
    w = max(0.0, min(1.0, w))
    return 0.9 + 0.1 * w


@dataclass
class CandidateItem:
    """Internal fused candidate used for re-ranking, collapsing, and source capping."""

    article_id: UUID
    title: str
    url: str
    source_id: str
    source_name: str
    trust_weight: float
    published_at: datetime
    published_at_source: str
    language: str
    summary: str | None
    matched_in: list[str]
    body_indexed: bool
    rrf_score: float
    lexical_rank: int | None
    semantic_rank: int | None
    embedding: Sequence[float] | None = None
    normalized_title: str = ""
    age_hours: float = 0.0
    recency_factor: float = 1.0
    trust_factor: float = 1.0
    final_score: float = 0.0
    also_reported_by: list[AlsoReportedBy] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.normalized_title:
            self.normalized_title = normalize_title(self.title)


def rerank_candidates(
    candidates: list[CandidateItem],
    *,
    freshness: FreshnessLevel = "normal",
    reference_time: datetime | None = None,
) -> list[CandidateItem]:
    """Apply D18 recency and trust factors and sort by final_score DESC."""
    if not candidates:
        return []

    now = reference_time or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    known_ages: list[float] = []
    for c in candidates:
        pub = c.published_at
        if pub.tzinfo is None:
            pub = pub.replace(tzinfo=timezone.utc)
        c.age_hours = max(0.0, (now - pub).total_seconds() / 3600.0)
        if c.published_at_source != "discovered":
            known_ages.append(c.age_hours)

    if known_ages:
        sorted_ages = sorted(known_ages)
        mid = len(sorted_ages) // 2
        if len(sorted_ages) % 2 == 1:
            median_age = sorted_ages[mid]
        else:
            median_age = 0.5 * (sorted_ages[mid - 1] + sorted_ages[mid])
    else:
        all_ages = sorted(c.age_hours for c in candidates)
        median_age = all_ages[len(all_ages) // 2]

    for c in candidates:
        effective_age = median_age if c.published_at_source == "discovered" else c.age_hours
        c.recency_factor = compute_recency_factor(effective_age, freshness)
        c.trust_factor = compute_trust_factor(c.trust_weight)
        c.final_score = c.rrf_score * c.recency_factor * c.trust_factor

    return sorted(
        candidates,
        key=lambda c: (-c.final_score, -c.published_at.timestamp(), str(c.article_id)),
    )


def collapse_near_duplicates(
    candidates: list[CandidateItem],
    *,
    cosine_threshold: float = 0.92,
) -> list[CandidateItem]:
    """Collapse near-duplicates (cosine >= 0.92 or identical normalized title) into also_reported_by (D20)."""
    kept: list[CandidateItem] = []
    for cand in candidates:
        matched_rep: CandidateItem | None = None
        matched_sim: float = 1.0

        for rep in kept:
            same_title = (
                cand.normalized_title != ""
                and cand.normalized_title == rep.normalized_title
            )
            sim = cosine_similarity(cand.embedding, rep.embedding)
            high_cosine = sim is not None and sim >= cosine_threshold
            if same_title or high_cosine:
                matched_rep = rep
                matched_sim = sim if sim is not None else 1.0
                break

        if matched_rep is not None:
            matched_rep.also_reported_by.append(
                AlsoReportedBy(
                    source=cand.source_id,
                    url=cand.url,
                    similarity=round(matched_sim, 4),
                )
            )
        else:
            kept.append(cand)

    return kept


def apply_source_cap(
    candidates: list[CandidateItem],
    *,
    max_per_source: int = 3,
    limit: int = 10,
    offset: int = 0,
) -> list[tuple[CandidateItem, bool]]:
    """Enforce max_per_source per page unless the page cannot be filled otherwise (D20)."""
    if limit <= 0 or not candidates:
        return []

    remaining = list(candidates)
    paged_output: list[CandidateItem] = []
    demoted_ids: set[UUID] = set()
    needed = offset + limit

    while remaining and len(paged_output) < needed:
        page_items: list[CandidateItem] = []
        deferred: list[CandidateItem] = []
        counts: dict[str, int] = {}

        for cand in remaining:
            if len(page_items) < limit and counts.get(cand.source_id, 0) < max_per_source:
                counts[cand.source_id] = counts.get(cand.source_id, 0) + 1
                page_items.append(cand)
            else:
                if len(page_items) < limit:
                    demoted_ids.add(cand.article_id)
                deferred.append(cand)

        if len(page_items) < limit and deferred:
            fill_count = limit - len(page_items)
            page_items.extend(deferred[:fill_count])
            remaining = deferred[fill_count:]
        else:
            remaining = deferred

        paged_output.extend(page_items)

    return [(cand, cand.article_id in demoted_ids) for cand in paged_output[offset : offset + limit]]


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


def log_search_query(conn: psycopg.Connection, response: SearchResponse) -> int:
    """Log query to query_log without caller identifiers (D22, AC #8)."""
    top_ids = [r.id for r in response.results[:10]]
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO query_log (
                    q,
                    params,
                    top_article_ids,
                    candidates_lexical,
                    candidates_semantic,
                    took_ms
                )
                VALUES (
                    %(q)s,
                    %(params)s,
                    %(top_article_ids)s,
                    %(candidates_lexical)s,
                    %(candidates_semantic)s,
                    %(took_ms)s
                )
                RETURNING id
                """,
                {
                    "q": response.query,
                    "params": Jsonb(response.applied_params),
                    "top_article_ids": top_ids,
                    "candidates_lexical": response.candidates_lexical,
                    "candidates_semantic": response.candidates_semantic,
                    "took_ms": response.took_ms,
                },
            )
            row = cur.fetchone()
    return int(row[0])


def search_articles(
    conn: psycopg.Connection,
    model,
    q: str,
    *,
    lang: str | None = None,
    sources: list[str] | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    freshness: FreshnessLevel = "normal",
    limit: int = 10,
    offset: int = 0,
    explain: bool = False,
    mode: SearchMode = "hybrid",
    as_of: datetime | None = None,
    log_query: bool = False,
) -> SearchResponse:
    """Run lexical, semantic, hybrid, or hybrid_no_body RRF search with re-ranking, collapsing, and source cap (D17-D22)."""
    if mode not in ("hybrid", "lexical", "semantic", "hybrid_no_body"):
        raise ValueError(f"Unsupported search mode: {mode!r}")
    if freshness not in ("off", "normal", "high"):
        raise ValueError(f"Unsupported freshness level: {freshness!r}")

    start = time.perf_counter()
    register_vector(conn)

    parsed = parse_query_operators(q)
    q_clean = parsed.clean_q

    # Explicit parameters win on conflict with operators (D22)
    effective_lang = lang.strip().lower() if lang else parsed.lang
    if sources:
        effective_sources = list(sources)
    elif parsed.sites:
        effective_sources = resolve_site_filters(conn, parsed.sites)
    else:
        effective_sources = None

    effective_from = date_from if date_from is not None else parsed.after
    effective_to = date_to if date_to is not None else parsed.before

    q_vec = embed_query(model, q_clean) if mode in ("hybrid", "semantic", "hybrid_no_body") else None

    where_sql, filter_params = _build_filter_clauses(
        lang=effective_lang,
        sources=effective_sources,
        date_from=effective_from,
        date_to=effective_to,
        as_of=as_of,
    )

    if effective_lang:
        ts_cfg = ts_config_for_language(effective_lang)
        lex_query_expr = f"websearch_to_tsquery('{ts_cfg}'::regconfig, %(q)s)"
    else:
        lex_query_expr = (
            "(websearch_to_tsquery('english'::regconfig, %(q)s)"
            " || websearch_to_tsquery('french'::regconfig, %(q)s)"
            " || websearch_to_tsquery('german'::regconfig, %(q)s)"
            " || websearch_to_tsquery('simple'::regconfig, %(q)s))"
        )

    tsv_expr = (
        "(setweight(to_tsvector(a.ts_config, a.title), 'A')"
        " || setweight(to_tsvector(a.ts_config, COALESCE(a.summary, '')), 'B'))"
        if mode == "hybrid_no_body"
        else "a.tsv"
    )

    if mode in ("hybrid", "lexical", "hybrid_no_body"):
        lexical_raw_sql = f"""
        SELECT
            a.article_id,
            ts_rank({tsv_expr}, lq.query) AS lex_score,
            a.published_at
        FROM articles a
        CROSS JOIN lex_q lq
        WHERE {where_sql}
          AND {tsv_expr} @@ lq.query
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

    if mode in ("hybrid", "semantic", "hybrid_no_body"):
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

    matched_body_expr = (
        "false"
        if mode == "hybrid_no_body"
        else "(f.lex_rank IS NOT NULL AND a.body IS NOT NULL AND to_tsvector(a.ts_config, a.body) @@ lq.query)"
    )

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
        COALESCE(a.canonical_url, a.url) AS url,
        a.source_id,
        src.name AS source_name,
        src.trust_weight,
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
        {matched_body_expr} AS matched_body,
        e.embedding,
        c.candidates_lexical,
        c.candidates_semantic,
        c.index_as_of
    FROM counts c
    LEFT JOIN fused f ON true
    LEFT JOIN articles a ON a.article_id = f.article_id
    LEFT JOIN sources src ON src.source_id = a.source_id
    LEFT JOIN article_embeddings_e5s e ON e.article_id = a.article_id
    CROSS JOIN lex_q lq
    ORDER BY f.rrf_score DESC NULLS LAST, a.published_at DESC NULLS LAST
    """

    query_params: dict[str, Any] = {
        **filter_params,
        "q": q_clean,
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
    candidates: list[CandidateItem] = []

    for row in rows:
        (
            article_id,
            title,
            url,
            source_id,
            source_name,
            trust_weight,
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
            embedding,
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

        candidates.append(
            CandidateItem(
                article_id=article_id,
                title=title,
                url=url,
                source_id=source_id,
                source_name=source_name,
                trust_weight=0.5 if trust_weight is None else float(trust_weight),
                published_at=published_at,
                published_at_source=published_at_source,
                language=language,
                summary=truncate_summary(summary, max_chars=300),
                matched_in=matched_in,
                body_indexed=bool(body_indexed),
                rrf_score=float(rrf_score),
                lexical_rank=lex_rank,
                semantic_rank=sem_rank,
                embedding=_coerce_vector(embedding),
            )
        )

    ref_time = as_of or datetime.now(timezone.utc)
    reranked = rerank_candidates(candidates, freshness=freshness, reference_time=ref_time)
    collapsed = collapse_near_duplicates(reranked)
    paged = apply_source_cap(collapsed, max_per_source=3, limit=limit, offset=offset)

    results: list[SearchResult] = []
    for cand, demoted in paged:
        explain_info = (
            ExplainInfo(
                lexical_rank=cand.lexical_rank,
                semantic_rank=cand.semantic_rank,
                rrf_score=cand.rrf_score,
                age_hours=round(cand.age_hours, 4),
                recency_factor=round(cand.recency_factor, 6),
                trust_factor=round(cand.trust_factor, 6),
                final_score=cand.final_score,
                collapsed_count=len(cand.also_reported_by),
                demoted_by_source_cap=demoted,
            )
            if explain
            else None
        )
        results.append(
            SearchResult(
                id=cand.article_id,
                title=cand.title,
                url=cand.url,
                source=SearchResultSource(id=cand.source_id, name=cand.source_name),
                published_at=cand.published_at,
                published_at_source=cand.published_at_source,
                language=cand.language,
                summary=cand.summary,
                matched_in=cand.matched_in,
                body_indexed=cand.body_indexed,
                also_reported_by=cand.also_reported_by,
                score=cand.final_score,
                lexical_rank=cand.lexical_rank,
                semantic_rank=cand.semantic_rank,
                explain=explain_info,
            )
        )

    took_ms = int((time.perf_counter() - start) * 1000)

    response = SearchResponse(
        query=q_clean,
        applied_params={
            "lang": effective_lang,
            "sources": effective_sources,
            "from": effective_from.isoformat() if effective_from else None,
            "to": effective_to.isoformat() if effective_to else None,
            "freshness": freshness,
            "limit": limit,
            "offset": offset,
            "explain": explain,
        },
        results=results,
        candidates_lexical=candidates_lexical,
        candidates_semantic=candidates_semantic,
        index_as_of=index_as_of,
        took_ms=took_ms,
    )

    if log_query:
        log_search_query(conn, response)

    return response
