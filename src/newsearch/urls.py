from __future__ import annotations

import uuid
from typing import Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

DEFAULT_TRACKING_PARAMS: frozenset[str] = frozenset({"fbclid", "gclid", "xtor"})


def normalize_url(
    url: str,
    *,
    strip_params: Iterable[str] = (),
    keep_params: Iterable[str] = (),
) -> str:
    """Normalize a URL according to D11 rules.

    - Lowercase scheme and host; convert host to IDNA ASCII.
    - Upgrade http -> https.
    - Remove default ports (:80, :443) and fragment.
    - Strip tracking params (utm_*, fbclid, gclid, xtor + per-source strip_params),
      unless explicitly listed in keep_params.
    - Sort remaining query parameters.
    - Preserve www. and trailing slashes.
    """
    raw = url.strip()
    if not raw:
        raise ValueError("URL cannot be empty")

    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme {parts.scheme!r} in {url!r}")

    # Upgrade http -> https
    scheme = "https"

    hostname = parts.hostname
    if not hostname:
        raise ValueError(f"URL missing host: {url!r}")

    # Convert host to IDNA ASCII and lowercase
    try:
        ascii_host = hostname.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise ValueError(f"Invalid hostname {hostname!r} in {url!r}") from exc

    # Remove default ports (80 and 443)
    port = parts.port
    if port in (80, 443):
        port = None

    # Bracket IPv6 literals if needed
    host_part = f"[{ascii_host}]" if ":" in ascii_host else ascii_host
    netloc = f"{host_part}:{port}" if port is not None else host_part

    strip_set = {p.strip().lower() for p in strip_params if p and p.strip()}
    keep_set = {p.strip().lower() for p in keep_params if p and p.strip()}

    filtered_params: list[tuple[str, str]] = []
    if parts.query:
        for key, value in parse_qsl(parts.query, keep_blank_values=True):
            key_lower = key.lower()
            if key_lower in keep_set:
                filtered_params.append((key, value))
            elif (
                key_lower.startswith("utm_")
                or key_lower in DEFAULT_TRACKING_PARAMS
                or key_lower in strip_set
            ):
                continue
            else:
                filtered_params.append((key, value))

    filtered_params.sort(key=lambda kv: (kv[0], kv[1]))
    query = urlencode(filtered_params, doseq=True)

    # Preserve path (including trailing slashes) and drop fragment
    return urlunsplit((scheme, netloc, parts.path, query, ""))


def article_id_for_url(normalized_url: str) -> uuid.UUID:
    """Return deterministic uuid5 for a normalized URL."""
    return uuid.uuid5(uuid.NAMESPACE_URL, normalized_url)


def extract_host(url: str) -> str:
    """Return lowercased IDNA ASCII host from a URL."""
    parts = urlsplit(url.strip())
    if not parts.hostname:
        raise ValueError(f"URL missing host: {url!r}")
    return parts.hostname.encode("idna").decode("ascii").lower()
