from __future__ import annotations

import gzip
import io
from pathlib import Path

from newsearch.ccnews_yield import (
    YieldCounts,
    configured_hosts_from_yaml,
    iter_warc_records,
    normalize_host,
    process_warc_stream,
    process_warc_stream_dual,
)


def _make_warc_record(
    warc_type: str,
    target_uri: str,
    payload: bytes,
    warc_date: str = "2026-11-30T12:00:00Z",
) -> bytes:
    header = (
        f"WARC/1.0\r\n"
        f"WARC-Type: {warc_type}\r\n"
        f"WARC-Target-URI: {target_uri}\r\n"
        f"WARC-Date: {warc_date}\r\n"
        f"Content-Length: {len(payload)}\r\n"
        f"\r\n"
    ).encode("utf-8")
    return header + payload + b"\r\n\r\n"


def _make_http_response(status: int, content_type: str, html: str) -> bytes:
    body = html.encode("utf-8")
    head = (
        f"HTTP/1.1 {status} OK\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"\r\n"
    ).encode("utf-8")
    return head + body


def _make_multimember_warc_gz(records: list[bytes]) -> bytes:
    buf = io.BytesIO()
    for rec in records:
        with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
            gz.write(rec)
    return buf.getvalue()


def test_normalize_host():
    assert normalize_host("https://WWW.BBC.COM/news/world-123") == "www.bbc.com"
    assert normalize_host("http://www.dw.com:8080/de/thema") == "www.dw.com"
    assert normalize_host("not-a-url") is None


def test_iter_warc_records_and_yield_counts_offline():
    en_html = (
        "<!doctype html><html lang='en'><head>"
        "<title>London summit opens on trade</title>"
        "<meta property='article:published_time' content='2026-11-30T09:15:00Z'>"
        "</head><body><p>Leaders met in London today to discuss trade agreements.</p></body></html>"
    )
    fr_html = (
        "<!doctype html><html lang='fr'><head>"
        "<title>Paris accueille le sommet européen</title>"
        "<meta property='article:published_time' content='2026-11-30T10:00:00Z'>"
        "</head><body><p>Les dirigeants européens se sont réunis à Paris ce matin.</p></body></html>"
    )
    de_html = (
        "<!doctype html><html lang='de'><head>"
        "<title>Berlin berät über neue Energiepolitik</title>"
        "<meta property='article:published_time' content='2026-11-30T11:00:00Z'>"
        "</head><body><p>Die Bundesregierung diskutiert heute über neue Maßnahmen.</p></body></html>"
    )
    no_date_html = (
        "<!doctype html><html lang='en'><head>"
        "<title>Homepage without article date</title>"
        "</head><body><p>Welcome to the news portal.</p></body></html>"
    )

    records = [
        _make_warc_record("warcinfo", "urn:uuid:1", b"software: test\r\n"),
        _make_warc_record("request", "https://www.bbc.com/news/1", b"GET /news/1 HTTP/1.1\r\n\r\n"),
        _make_warc_record(
            "response",
            "https://www.bbc.com/news/world-1",
            _make_http_response(200, "text/html; charset=utf-8", en_html),
        ),
        _make_warc_record(
            "response",
            "https://www.france24.com/fr/europe/1",
            _make_http_response(200, "text/html; charset=utf-8", fr_html),
        ),
        _make_warc_record(
            "response",
            "https://www.dw.com/de/politik/1",
            _make_http_response(200, "text/html; charset=utf-8", de_html),
        ),
        _make_warc_record(
            "response",
            "https://www.bbc.com/news",
            _make_http_response(200, "text/html; charset=utf-8", no_date_html),
        ),
        _make_warc_record(
            "response",
            "https://www.bbc.com/news/404",
            _make_http_response(404, "text/html", en_html),
        ),
        _make_warc_record(
            "response",
            "https://www.bbc.com/feed.xml",
            _make_http_response(200, "application/xml", "<rss/>"),
        ),
        _make_warc_record(
            "response",
            "https://unconfigured-example.org/news/1",
            _make_http_response(200, "text/html", en_html),
        ),
    ]
    warc_gz = _make_multimember_warc_gz(records)

    parsed = list(iter_warc_records(io.BytesIO(warc_gz)))
    assert len(parsed) == 9

    counts = process_warc_stream(
        io.BytesIO(warc_gz),
        {"www.bbc.com", "www.france24.com", "www.dw.com"},
    )
    assert counts.files_streamed == 1
    assert counts.total_records == 9
    assert counts.response_records == 7
    assert counts.host_matched_records == 6
    assert counts.usable_records == 3
    assert dict(counts.usable_by_language) == {"de": 1, "en": 1, "fr": 1}


def test_dual_stream_and_projection_go_no_go():
    en_html = (
        "<!doctype html><html lang='en'><head>"
        "<title>Global markets rally on Friday</title>"
        "<meta property='article:published_time' content='2026-11-30T08:00:00Z'>"
        "</head><body><p>Stock markets rose sharply across Europe and Asia.</p></body></html>"
    )
    warc_gz = _make_multimember_warc_gz(
        [
            _make_warc_record(
                "response",
                "https://www.bbc.com/news/business-1",
                _make_http_response(200, "text/html", en_html),
            ),
            _make_warc_record(
                "response",
                "https://www.lemonde.fr/economie/article/1",
                _make_http_response(200, "text/html", en_html),
            ),
        ]
    )

    cfg, exp = process_warc_stream_dual(
        io.BytesIO(warc_gz),
        configured_hosts={"www.bbc.com"},
        expanded_hosts={"www.bbc.com", "www.lemonde.fr"},
    )
    assert cfg.usable_records == 1
    assert exp.usable_records == 2

    proj_no_go = cfg.to_projection(target_files=10, threshold_per_file=200.0)
    assert proj_no_go["projected_usable_articles"] == 10
    assert proj_no_go["go_no_go"] == "NO-GO"

    high = YieldCounts(files_streamed=2, total_records=50000, response_records=45000, host_matched_records=600, usable_records=450)
    high.usable_by_language.update({"en": 250, "fr": 120, "de": 80})
    proj_go = high.to_projection(target_files=10, threshold_per_file=200.0)
    assert proj_go["usable_per_file"] == 225.0
    assert proj_go["projected_usable_articles"] == 2250
    assert proj_go["projected_by_language"] == {"de": 400, "en": 1250, "fr": 600}
    assert proj_go["go_no_go"] == "GO"


def test_configured_hosts_from_yaml():
    hosts = configured_hosts_from_yaml(Path("config/sources.yaml"))
    assert {"www.bbc.com", "www.bbc.co.uk", "www.france24.com", "www.dw.com"}.issubset(hosts)
