from __future__ import annotations

TS_CONFIG_BY_LANG: dict[str, str] = {
    "en": "english",
    "fr": "french",
    "de": "german",
}


def ts_config_for_language(lang: str | None) -> str:
    """Map an ISO language code to a Postgres text-search dictionary (D4, D10)."""
    if not lang:
        return "simple"
    return TS_CONFIG_BY_LANG.get(lang.strip().lower(), "simple")
