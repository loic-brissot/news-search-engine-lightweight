import pytest

from newsearch.urls import article_id_for_url, normalize_url


@pytest.mark.parametrize(
    "raw_url,strip_params,keep_params,expected",
    [
        # Tracking params stripped, remaining params sorted
        (
            "https://www.bbc.com/news/world-123?utm_source=twitter&z=2&a=1&fbclid=abc&gclid=xyz&xtor=RSS-1",
            [],
            [],
            "https://www.bbc.com/news/world-123?a=1&z=2",
        ),
        # http upgraded to https, default ports removed
        (
            "http://www.bbc.com:80/news/world-123",
            [],
            [],
            "https://www.bbc.com/news/world-123",
        ),
        (
            "https://www.bbc.com:443/news/world-123",
            [],
            [],
            "https://www.bbc.com/news/world-123",
        ),
        # Non-default port preserved
        (
            "http://example.com:8080/news/world-123",
            [],
            [],
            "https://example.com:8080/news/world-123",
        ),
        # Fragment removed
        (
            "https://www.france24.com/fr/monde/article#comments-section",
            [],
            [],
            "https://www.france24.com/fr/monde/article",
        ),
        # Lowercase scheme and host, IDNA ASCII conversion
        (
            "HTTP://MÜNCHEN.DE/nachrichten/politik",
            [],
            [],
            "https://xn--mnchen-3ya.de/nachrichten/politik",
        ),
        # Preserve www. and trailing slashes
        (
            "https://www.dw.com/de/themen/",
            [],
            [],
            "https://www.dw.com/de/themen/",
        ),
        (
            "https://dw.com/de/themen",
            [],
            [],
            "https://dw.com/de/themen",
        ),
        # Per-source strip_params
        (
            "https://www.example.com/article?id=42&ref=homepage&session=999",
            ["ref", "session"],
            [],
            "https://www.example.com/article?id=42",
        ),
        # Per-source keep_params overrides default tracking & strip_params
        (
            "https://www.example.com/article?utm_source=keepme&utm_medium=dropme&id=42&ref=keepref",
            ["ref"],
            ["utm_source", "ref"],
            "https://www.example.com/article?id=42&ref=keepref&utm_source=keepme",
        ),
    ],
)
def test_normalize_url_table(
    raw_url: str,
    strip_params: list[str],
    keep_params: list[str],
    expected: str,
):
    assert (
        normalize_url(raw_url, strip_params=strip_params, keep_params=keep_params)
        == expected
    )


def test_article_id_for_url_is_deterministic_uuid5():
    u1 = normalize_url("http://www.bbc.com/news/world-123?utm_source=rss#top")
    u2 = normalize_url("https://www.bbc.com/news/world-123?fbclid=xyz")
    assert u1 == u2
    assert article_id_for_url(u1) == article_id_for_url(u2)
    assert article_id_for_url(u1).version == 5


@pytest.mark.parametrize("bad_url", ["", "   ", "ftp://example.com/file", "/relative/path"])
def test_normalize_url_rejects_invalid_urls(bad_url: str):
    with pytest.raises(ValueError):
        normalize_url(bad_url)
