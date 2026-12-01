import pytest

from newsearch.lang import (
    detect_article_language,
    normalize_declared_language,
    ts_config_for_language,
)


def test_ts_config_mapping():
    assert ts_config_for_language("en") == "english"
    assert ts_config_for_language("FR") == "french"
    assert ts_config_for_language("de") == "german"
    assert ts_config_for_language("it") == "simple"
    assert ts_config_for_language("und") == "simple"
    assert ts_config_for_language(None) == "simple"


def test_normalize_declared_language():
    assert normalize_declared_language("en-US") == "en"
    assert normalize_declared_language("fr_FR") == "fr"
    assert normalize_declared_language("DE") == "de"
    assert normalize_declared_language("und") is None
    assert normalize_declared_language("") is None
    assert normalize_declared_language(None) is None


# 20+ tricky headlines covering D10 rules: short text, confident EN/FR/DE,
# unsupported languages (IT, ES, PT), conflicts, page_lang precedence, and und.
@pytest.mark.parametrize(
    ("text", "page_lang", "feed_lang", "exp_lang", "exp_source", "exp_conflict", "exp_ts"),
    [
        # 1. Confident English agreeing with feed_lang
        (
            "European leaders meet in Brussels to finalize the winter energy plan. Officials said the agreement will strengthen grid resilience across member states.",
            None,
            "en",
            "en",
            "detected",
            False,
            "english",
        ),
        # 2. Confident French agreeing with feed_lang
        (
            "Les dirigeants européens se réunissent à Bruxelles pour discuter du budget.",
            None,
            "fr",
            "fr",
            "detected",
            False,
            "french",
        ),
        # 3. Confident German agreeing with feed_lang
        (
            "Europäische Staats- und Regierungschefs treffen sich in Brüssel zur Energiepolitik.",
            None,
            "de",
            "de",
            "detected",
            False,
            "german",
        ),
        # 4. Short headline (<40 letters) falls back to feed_lang
        ("Market rally continues", None, "en", "en", "declared", False, "english"),
        # 5. Short headline (<40 letters) with page_lang overrides feed_lang
        ("La bourse monte", "fr-FR", "en", "fr", "declared", False, "french"),
        # 6. Short French headline with lots of punctuation/numbers
        ("CAC 40: +2,3% à 14h30!", None, "fr", "fr", "declared", False, "french"),
        # 7. Short German headline
        ("DAX steigt deutlich", None, "de", "de", "declared", False, "german"),
        # 8. Confident French in an English-declared feed -> detector wins + conflict
        (
            "Le gouvernement français annonce un nouveau plan pour les transports ferroviaires.",
            None,
            "en",
            "fr",
            "detected",
            True,
            "french",
        ),
        # 9. Confident German in a French-declared feed -> detector wins + conflict
        (
            "Die Bundesregierung plant neue Investitionen in erneuerbare Energien im nächsten Jahr.",
            None,
            "fr",
            "de",
            "detected",
            True,
            "german",
        ),
        # 10. Confident English in a German-declared feed -> detector wins + conflict
        (
            "Central bank officials signal patience on interest rates amid cooling inflation, noting that upcoming economic data will guide their next policy decision.",
            None,
            "de",
            "en",
            "detected",
            True,
            "english",
        ),
        # 11. Unsupported language (Italian) detected confidently -> kept with 'simple'
        (
            "Il governo italiano approva nuove misure per sostenere la crescita economica nazionale.",
            None,
            "fr",
            "it",
            "detected",
            True,
            "simple",
        ),
        # 12. Unsupported language (Spanish) without declared -> detected, simple
        (
            "El gobierno español anuncia nuevas medidas económicas para apoyar a las familias.",
            None,
            None,
            "es",
            "detected",
            False,
            "simple",
        ),
        # 13. Unsupported language (Portuguese) agreeing with declared
        (
            "O governo português apresentou hoje novas propostas para a transição energética.",
            None,
            "pt",
            "pt",
            "detected",
            False,
            "simple",
        ),
        # 14. Empty text with declared language -> declared
        ("", None, "fr", "fr", "declared", False, "french"),
        # 15. Empty text with no declared language -> und
        ("", None, None, "und", "und", False, "simple"),
        # 16. Punctuation/numbers only with no declared language -> und
        ("12345 — ??? !!!", None, None, "und", "und", False, "simple"),
        # 17. Short ambiguous text with no declared language -> und
        ("Breaking news", None, None, "und", "und", False, "simple"),
        # 18. Short text with 'und' as declared -> und
        ("Update", None, "und", "und", "und", False, "simple"),
        # 19. Page lang matches detected even when feed_lang differs -> no conflict
        (
            "Les négociations commerciales reprennent cette semaine à Genève entre les délégations.",
            "fr",
            "en",
            "fr",
            "detected",
            False,
            "french",
        ),
        # 20. Confident English with no declared language -> detected, no conflict
        (
            "Scientists discover high-efficiency battery chemistry using abundant minerals.",
            None,
            None,
            "en",
            "detected",
            False,
            "english",
        ),
    ],
)
def test_detect_article_language_d10_rules(
    text: str,
    page_lang: str | None,
    feed_lang: str | None,
    exp_lang: str,
    exp_source: str,
    exp_conflict: bool,
    exp_ts: str,
):
    decision = detect_article_language(text, page_lang=page_lang, feed_lang=feed_lang)
    assert decision.language == exp_lang
    assert decision.language_source == exp_source
    assert decision.language_conflict is exp_conflict
    assert decision.ts_config == exp_ts
