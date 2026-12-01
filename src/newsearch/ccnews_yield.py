from __future__ import annotations

import argparse
import gzip
import io
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Iterable, Iterator
from urllib.parse import urlparse

import httpx
import trafilatura
from lingua import Language, LanguageDetector, LanguageDetectorBuilder

from newsearch.config import load_sources_config

CC_NEWS_BASE_URL = "https://data.commoncrawl.org"
DEFAULT_GO_THRESHOLD_PER_FILE = 200.0
DEFAULT_PROJECTION_FILES = 10

# Realistic EN/FR/DE news publisher hosts for spike comparison when sources.yaml
# only has the initial 3 seed publishers (D2 targets ~20-40 feeds in EN/FR/DE).
EXPANDED_EN_FR_DE_HOSTS: dict[str, str] = {
    # EN
    "www.bbc.com": "bbc",
    "www.bbc.co.uk": "bbc",
    "www.theguardian.com": "guardian",
    "www.reuters.com": "reuters",
    "apnews.com": "apnews",
    "www.nytimes.com": "nytimes",
    "www.washingtonpost.com": "washingtonpost",
    "www.npr.org": "npr",
    "www.aljazeera.com": "aljazeera",
    "www.euronews.com": "euronews",
    # FR
    "www.france24.com": "france24",
    "www.lemonde.fr": "lemonde",
    "www.lefigaro.fr": "lefigaro",
    "www.liberation.fr": "liberation",
    "www.francetvinfo.fr": "francetvinfo",
    "www.rfi.fr": "rfi",
    "www.20minutes.fr": "20minutes",
    "www.lesechos.fr": "lesechos",
    # DE
    "www.dw.com": "dw",
    "www.spiegel.de": "spiegel",
    "www.zeit.de": "zeit",
    "www.faz.net": "faz",
    "www.tagesschau.de": "tagesschau",
    "www.sueddeutsche.de": "sueddeutsche",
    "www.welt.de": "welt",
    "www.heise.de": "heise",
}

_CHARSET_RE = re.compile(r"charset=([a-zA-Z0-9._-]+)", re.IGNORECASE)
_HTML_LANG_RE = re.compile(r"<html[^>]*\blang=[\"']([a-zA-Z-]+)[\"']", re.IGNORECASE)

_LINGUA_TO_ISO: dict[Language, str] = {
    Language.ENGLISH: "en",
    Language.FRENCH: "fr",
    Language.GERMAN: "de",
}


class _ChunkedByteStream(io.RawIOBase):
    """Adapts an iterator of byte chunks into a readable binary stream without buffering to disk."""

    def __init__(self, chunks: Iterator[bytes]) -> None:
        self._chunks = chunks
        self._buf = bytearray()
        self._eof = False

    def readable(self) -> bool:
        return True

    def readinto(self, b: bytearray | memoryview) -> int:
        if self._eof and not self._buf:
            return 0
        while not self._buf and not self._eof:
            try:
                chunk = next(self._chunks)
                if chunk:
                    self._buf.extend(chunk)
            except StopIteration:
                self._eof = True
                break
        if not self._buf:
            return 0
        n = min(len(b), len(self._buf))
        b[:n] = self._buf[:n]
        del self._buf[:n]
        return n


@dataclass
class WarcRecord:
    warc_type: str
    target_uri: str
    warc_date: str
    headers: dict[str, str]
    payload: bytes


@dataclass
class YieldCounts:
    files_streamed: int = 0
    total_records: int = 0
    response_records: int = 0
    host_matched_records: int = 0
    usable_records: int = 0
    usable_by_language: Counter[str] = field(default_factory=Counter)
    host_matched_by_language: Counter[str] = field(default_factory=Counter)
    host_matched_by_host: Counter[str] = field(default_factory=Counter)
    usable_by_host: Counter[str] = field(default_factory=Counter)

    def to_projection(
        self,
        target_files: int = DEFAULT_PROJECTION_FILES,
        threshold_per_file: float = DEFAULT_GO_THRESHOLD_PER_FILE,
    ) -> dict[str, object]:
        files = max(self.files_streamed, 1)
        usable_per_file = self.usable_records / files
        projected_total = round(usable_per_file * target_files)
        projected_by_lang = {
            lang: round((count / files) * target_files)
            for lang, count in sorted(self.usable_by_language.items())
        }
        return {
            "files_streamed": self.files_streamed,
            "total_records": self.total_records,
            "response_records": self.response_records,
            "host_matched_records": self.host_matched_records,
            "usable_records": self.usable_records,
            "usable_per_file": round(usable_per_file, 2),
            "target_files": target_files,
            "projected_usable_articles": projected_total,
            "projected_by_language": projected_by_lang,
            "usable_by_language": dict(sorted(self.usable_by_language.items())),
            "host_matched_by_language": dict(sorted(self.host_matched_by_language.items())),
            "host_matched_by_host": dict(self.host_matched_by_host.most_common()),
            "usable_by_host": dict(self.usable_by_host.most_common()),
            "threshold_per_file": threshold_per_file,
            "go_no_go": "GO" if usable_per_file >= threshold_per_file else "NO-GO",
        }


def normalize_host(uri: str) -> str | None:
    if not uri:
        return None
    parsed = urlparse(uri.strip())
    host = parsed.hostname
    return host.lower() if host else None


def iter_warc_records(gz_stream: BinaryIO) -> Iterator[WarcRecord]:
    """Stream WARC records from a gzipped WARC binary stream without storing to disk."""
    with gzip.GzipFile(fileobj=gz_stream, mode="rb") as warc_fp:
        while True:
            line = warc_fp.readline()
            if not line:
                break
            # Skip any blank separator lines between records
            while line in (b"\r\n", b"\n"):
                line = warc_fp.readline()
                if not line:
                    return
            if not line.startswith(b"WARC/"):
                continue

            headers: dict[str, str] = {}
            while True:
                hline = warc_fp.readline()
                if not hline or hline in (b"\r\n", b"\n"):
                    break
                decoded = hline.decode("latin-1").strip()
                if ":" in decoded:
                    k, v = decoded.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            content_length = int(headers.get("content-length", "0"))
            payload = _read_exact(warc_fp, content_length) if content_length > 0 else b""

            # Consume standard WARC trailing CRLFCRLF (up to 4 bytes)
            _consume_record_trailer(warc_fp)

            yield WarcRecord(
                warc_type=headers.get("warc-type", "").lower(),
                target_uri=headers.get("warc-target-uri", ""),
                warc_date=headers.get("warc-date", ""),
                headers=headers,
                payload=payload,
            )


def _read_exact(fp: BinaryIO, n: int) -> bytes:
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = fp.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _consume_record_trailer(fp: BinaryIO) -> None:
    # WARC records are followed by \r\n\r\n; peek/read line-wise safely.
    for _ in range(2):
        pos_or_line = fp.readline()
        if not pos_or_line or pos_or_line not in (b"\r\n", b"\n"):
            break


def parse_http_response(payload: bytes) -> tuple[int | None, dict[str, str], bytes]:
    """Split a WARC response payload into (status_code, http_headers, body_bytes)."""
    sep = b"\r\n\r\n"
    idx = payload.find(sep)
    if idx == -1:
        sep = b"\n\n"
        idx = payload.find(sep)
    if idx == -1:
        return None, {}, b""

    raw_head = payload[:idx].decode("latin-1", errors="replace")
    body = payload[idx + len(sep) :]
    lines = raw_head.splitlines()
    if not lines:
        return None, {}, b""

    status_code: int | None = None
    parts = lines[0].split()
    if len(parts) >= 2 and parts[0].upper().startswith("HTTP/"):
        try:
            status_code = int(parts[1])
        except ValueError:
            status_code = None

    http_headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            http_headers[k.strip().lower()] = v.strip()

    return status_code, http_headers, body


def decode_html(body: bytes, content_type: str | None) -> str:
    encoding = "utf-8"
    if content_type:
        m = _CHARSET_RE.search(content_type)
        if m:
            encoding = m.group(1).strip()
    try:
        return body.decode(encoding, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def extract_title_and_date(html: str) -> tuple[str | None, str | None, str | None]:
    """Return (title, date, description) extracted via trafilatura."""
    meta = trafilatura.extract_metadata(html)
    if meta is None:
        return None, None, None
    title = meta.title.strip() if meta.title and meta.title.strip() else None
    date = meta.date.strip() if meta.date and meta.date.strip() else None
    desc = meta.description.strip() if meta.description and meta.description.strip() else None
    return title, date, desc


def detect_language(
    title: str | None,
    description: str | None,
    html: str,
    detector: LanguageDetector | None = None,
) -> str:
    """Detect language (en/fr/de/other/und) using lingua with <html lang> fallback."""
    sample_parts = [p for p in (title, description) if p]
    sample = " ".join(sample_parts).strip()

    if detector is not None and len(sample) >= 20:
        lang = detector.detect_language_of(sample)
        if lang is not None:
            return _LINGUA_TO_ISO.get(lang, lang.iso_code_639_1.name.lower())

    m = _HTML_LANG_RE.search(html[:4096])
    if m:
        code = m.group(1).split("-")[0].strip().lower()
        if code:
            return code

    if detector is not None and sample:
        lang = detector.detect_language_of(sample)
        if lang is not None:
            return _LINGUA_TO_ISO.get(lang, lang.iso_code_639_1.name.lower())

    return "und"


def process_warc_stream(
    gz_stream: BinaryIO,
    article_hosts: set[str],
    *,
    counts: YieldCounts | None = None,
    detector: LanguageDetector | None = None,
) -> YieldCounts:
    """Stream a single gzipped WARC stream and update YieldCounts."""
    if counts is None:
        counts = YieldCounts()
    if detector is None:
        detector = build_default_detector()

    normalized_hosts = {h.strip().lower() for h in article_hosts}
    counts.files_streamed += 1

    for record in iter_warc_records(gz_stream):
        counts.total_records += 1
        if record.warc_type != "response":
            continue
        counts.response_records += 1

        host = normalize_host(record.target_uri)
        if not host or host not in normalized_hosts:
            continue

        counts.host_matched_records += 1
        counts.host_matched_by_host[host] += 1

        status_code, http_headers, body = parse_http_response(record.payload)
        if status_code is None or not (200 <= status_code < 300):
            counts.host_matched_by_language["und"] += 1
            continue

        content_type = http_headers.get("content-type", "")
        if content_type and "html" not in content_type.lower():
            counts.host_matched_by_language["und"] += 1
            continue

        html = decode_html(body, content_type)
        title, date, desc = extract_title_and_date(html)
        lang = detect_language(title, desc, html, detector=detector)
        counts.host_matched_by_language[lang] += 1

        if title and date:
            counts.usable_records += 1
            counts.usable_by_language[lang] += 1
            counts.usable_by_host[host] += 1

    return counts


def process_warc_stream_dual(
    gz_stream: BinaryIO,
    configured_hosts: set[str],
    expanded_hosts: set[str],
    *,
    configured_counts: YieldCounts | None = None,
    expanded_counts: YieldCounts | None = None,
    detector: LanguageDetector | None = None,
) -> tuple[YieldCounts, YieldCounts]:
    """Stream a WARC.gz once and count against both configured_hosts and expanded_hosts."""
    if configured_counts is None:
        configured_counts = YieldCounts()
    if expanded_counts is None:
        expanded_counts = YieldCounts()
    if detector is None:
        detector = build_default_detector()

    cfg_set = {h.strip().lower() for h in configured_hosts}
    exp_set = {h.strip().lower() for h in expanded_hosts} | cfg_set

    configured_counts.files_streamed += 1
    expanded_counts.files_streamed += 1

    for record in iter_warc_records(gz_stream):
        configured_counts.total_records += 1
        expanded_counts.total_records += 1
        if record.warc_type != "response":
            continue
        configured_counts.response_records += 1
        expanded_counts.response_records += 1

        host = normalize_host(record.target_uri)
        if not host or host not in exp_set:
            continue

        in_cfg = host in cfg_set
        expanded_counts.host_matched_records += 1
        expanded_counts.host_matched_by_host[host] += 1
        if in_cfg:
            configured_counts.host_matched_records += 1
            configured_counts.host_matched_by_host[host] += 1

        status_code, http_headers, body = parse_http_response(record.payload)
        if status_code is None or not (200 <= status_code < 300):
            expanded_counts.host_matched_by_language["und"] += 1
            if in_cfg:
                configured_counts.host_matched_by_language["und"] += 1
            continue

        content_type = http_headers.get("content-type", "")
        if content_type and "html" not in content_type.lower():
            expanded_counts.host_matched_by_language["und"] += 1
            if in_cfg:
                configured_counts.host_matched_by_language["und"] += 1
            continue

        html = decode_html(body, content_type)
        title, date, desc = extract_title_and_date(html)
        lang = detect_language(title, desc, html, detector=detector)

        expanded_counts.host_matched_by_language[lang] += 1
        if in_cfg:
            configured_counts.host_matched_by_language[lang] += 1

        if title and date:
            expanded_counts.usable_records += 1
            expanded_counts.usable_by_language[lang] += 1
            expanded_counts.usable_by_host[host] += 1
            if in_cfg:
                configured_counts.usable_records += 1
                configured_counts.usable_by_language[lang] += 1
                configured_counts.usable_by_host[host] += 1

    return configured_counts, expanded_counts


def build_default_detector() -> LanguageDetector:
    return LanguageDetectorBuilder.from_languages(
        Language.ENGLISH,
        Language.FRENCH,
        Language.GERMAN,
    ).build()


def fetch_recent_warc_paths(
    client: httpx.Client,
    count: int = 2,
    now: datetime | None = None,
) -> list[str]:
    """Fetch the most recent CC-NEWS WARC paths from monthly warc.paths.gz."""
    if now is None:
        now = datetime.now(timezone.utc)

    year, month = now.year, now.month
    for _ in range(3):
        paths_url = f"{CC_NEWS_BASE_URL}/crawl-data/CC-NEWS/{year:04d}/{month:02d}/warc.paths.gz"
        resp = client.get(paths_url, timeout=30.0)
        if resp.status_code == 200:
            lines = gzip.decompress(resp.content).decode("utf-8").splitlines()
            warc_lines = [ln.strip() for ln in lines if ln.strip().endswith(".warc.gz")]
            if warc_lines:
                return warc_lines[-count:]
        # Step back one month
        month -= 1
        if month == 0:
            month = 12
            year -= 1

    raise RuntimeError("Could not locate any recent CC-NEWS warc.paths.gz")


def stream_remote_warc(
    client: httpx.Client,
    warc_path: str,
    configured_hosts: set[str],
    expanded_hosts: set[str] | None = None,
    *,
    configured_counts: YieldCounts | None = None,
    expanded_counts: YieldCounts | None = None,
    detector: LanguageDetector | None = None,
) -> tuple[YieldCounts, YieldCounts | None]:
    """Stream one remote CC-NEWS WARC file over HTTP without storing it on disk."""
    url = warc_path if warc_path.startswith("http") else f"{CC_NEWS_BASE_URL}/{warc_path.lstrip('/')}"
    with client.stream("GET", url, timeout=120.0) as resp:
        resp.raise_for_status()
        raw_stream = _ChunkedByteStream(resp.iter_bytes(chunk_size=65536))
        buffered = io.BufferedReader(raw_stream, buffer_size=65536)
        if expanded_hosts is not None:
            cfg, exp = process_warc_stream_dual(
                buffered,
                configured_hosts,
                expanded_hosts,
                configured_counts=configured_counts,
                expanded_counts=expanded_counts,
                detector=detector,
            )
            return cfg, exp
        cfg = process_warc_stream(
            buffered,
            configured_hosts,
            counts=configured_counts,
            detector=detector,
        )
        return cfg, None


def configured_hosts_from_yaml(config_path: Path) -> set[str]:
    cfg = load_sources_config(config_path)
    return {host for src in cfg.sources if src.enabled for host in src.article_hosts}


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stream CC-NEWS WARC files and measure article yield.")
    parser.add_argument("--config", type=Path, default=Path("config/sources.yaml"))
    parser.add_argument("--files", type=int, default=2, help="Number of recent CC-NEWS WARC files to stream")
    parser.add_argument("--threshold", type=float, default=DEFAULT_GO_THRESHOLD_PER_FILE)
    parser.add_argument("--target-files", type=int, default=DEFAULT_PROJECTION_FILES)
    parser.add_argument("--include-expanded-hosts", action="store_true")
    parser.add_argument("--warc-path", action="append", default=[], help="Explicit WARC path(s) or URL(s)")
    args = parser.parse_args(list(argv) if argv is not None else None)

    configured_hosts = configured_hosts_from_yaml(args.config)
    expanded_hosts = set(EXPANDED_EN_FR_DE_HOSTS.keys()) if args.include_expanded_hosts else None
    detector = build_default_detector()

    cfg_counts = YieldCounts()
    exp_counts = YieldCounts() if expanded_hosts is not None else None

    with httpx.Client(follow_redirects=True, headers={"User-Agent": "LinkupNewsBot/0.1"}) as client:
        warc_paths = args.warc_path or fetch_recent_warc_paths(client, count=args.files)
        for wp in warc_paths:
            stream_remote_warc(
                client,
                wp,
                configured_hosts,
                expanded_hosts,
                configured_counts=cfg_counts,
                expanded_counts=exp_counts,
                detector=detector,
            )

    output: dict[str, object] = {
        "warc_paths": warc_paths,
        "configured_hosts_count": len(configured_hosts),
        "configured_sources": cfg_counts.to_projection(
            target_files=args.target_files,
            threshold_per_file=args.threshold,
        ),
    }
    if exp_counts is not None and expanded_hosts is not None:
        output["expanded_hosts_count"] = len(expanded_hosts | configured_hosts)
        output["expanded_en_fr_de_26_hosts"] = exp_counts.to_projection(
            target_files=args.target_files,
            threshold_per_file=args.threshold,
        )

    print(json.dumps(output, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
