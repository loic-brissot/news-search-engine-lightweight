from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from lingua import LanguageDetector, LanguageDetectorBuilder

from newsearch.schema import LanguageSource

TS_CONFIG_BY_LANG: dict[str, str] = {
    "en": "english",
    "fr": "french",
    "de": "german",
}

MIN_DETECTION_LETTERS = 40
MIN_DETECTION_CONFIDENCE = 0.8


@dataclass(frozen=True)
class LanguageDecision:
    language: str
    language_source: LanguageSource
    language_conflict: bool
    ts_config: str


def ts_config_for_language(lang: str | None) -> str:
    """Map an ISO language code to a Postgres text-search dictionary (D4, D10)."""
    if not lang:
        return "simple"
    return TS_CONFIG_BY_LANG.get(lang.strip().lower(), "simple")


def normalize_declared_language(lang: str | None) -> str | None:
    """Normalize a BCP-47 / ISO language tag to its lowercase primary subtag."""
    if not lang:
        return None
    primary = lang.strip().replace("_", "-").split("-", 1)[0].lower()
    if not primary or primary == "und":
        return None
    return primary


@lru_cache(maxsize=1)
def get_language_detector() -> LanguageDetector:
    """Build and cache lingua detector loaded with all languages (D10)."""
    return LanguageDetectorBuilder.from_all_languages().build()


def _letter_count(text: str) -> int:
    return sum(1 for ch in text if ch.isalpha())


def detect_article_language(
    text: str | None,
    *,
    page_lang: str | None = None,
    feed_lang: str | None = None,
    detector: LanguageDetector | None = None,
) -> LanguageDecision:
    """Determine article language according to D10 rules.

    - Short text (< 40 letters) or confidence < 0.8: use declared language
      (page <html lang>, then feed config), language_source = 'declared'.
    - Confident and agrees with declared: language_source = 'detected', conflict = False.
    - Confident and disagrees with declared: detector wins, language_source = 'detected',
      language_conflict = True.
    - No usable text and no declared language: 'und', language_source = 'und'.
    """
    declared = normalize_declared_language(page_lang) or normalize_declared_language(feed_lang)
    cleaned = (text or "").strip()

    if _letter_count(cleaned) < MIN_DETECTION_LETTERS:
        if declared:
            return LanguageDecision(
                language=declared,
                language_source="declared",
                language_conflict=False,
                ts_config=ts_config_for_language(declared),
            )
        return LanguageDecision(
            language="und",
            language_source="und",
            language_conflict=False,
            ts_config="simple",
        )

    det = detector or get_language_detector()
    confidences = det.compute_language_confidence_values(cleaned)
    top = confidences[0] if confidences else None

    if top is None or top.value < MIN_DETECTION_CONFIDENCE:
        if declared:
            return LanguageDecision(
                language=declared,
                language_source="declared",
                language_conflict=False,
                ts_config=ts_config_for_language(declared),
            )
        return LanguageDecision(
            language="und",
            language_source="und",
            language_conflict=False,
            ts_config="simple",
        )

    detected_code = top.language.iso_code_639_1.name.lower()
    conflict = declared is not None and detected_code != declared
    return LanguageDecision(
        language=detected_code,
        language_source="detected",
        language_conflict=conflict,
        ts_config=ts_config_for_language(detected_code),
    )
