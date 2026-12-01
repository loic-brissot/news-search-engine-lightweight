from pathlib import Path
from unittest.mock import MagicMock

import pytest

from newsearch.config import ConfigError, load_sources_config, sync_sources

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_real_sources_yaml_is_valid_and_multilingual():
    cfg = load_sources_config(REPO_ROOT / "config" / "sources.yaml")
    enabled_feeds = [feed for src in cfg.sources if src.enabled for feed in src.feeds]
    assert 20 <= len(enabled_feeds) <= 40
    languages = {feed.language for feed in enabled_feeds}
    assert {"en", "fr", "de"}.issubset(languages)
    for lang in ("en", "fr", "de"):
        assert sum(1 for feed in enabled_feeds if feed.language == lang) >= 5


def test_missing_config_raises_clear_error(tmp_path: Path):
    with pytest.raises(ConfigError, match="not found"):
        load_sources_config(tmp_path / "missing.yaml")


def test_invalid_yaml_syntax_raises_clear_error(tmp_path: Path):
    bad = tmp_path / "sources.yaml"
    bad.write_text("sources:\n  - id: [unclosed\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Invalid YAML syntax"):
        load_sources_config(bad)


def test_non_mapping_yaml_raises_clear_error(tmp_path: Path):
    bad = tmp_path / "sources.yaml"
    bad.write_text("- just a list\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="top-level YAML value must be a mapping"):
        load_sources_config(bad)


def test_duplicate_source_ids_rejected(tmp_path: Path):
    bad = tmp_path / "sources.yaml"
    bad.write_text(
        """
sources:
  - id: bbc
    name: BBC
    homepage: https://www.bbc.com
    country: GB
    feeds:
      - url: https://feeds.bbci.co.uk/news/world/rss.xml
        language: en
        section: world
    article_hosts: [www.bbc.com]
  - id: bbc
    name: BBC Duplicate
    homepage: https://www.bbc.co.uk
    country: GB
    feeds:
      - url: https://feeds.bbci.co.uk/news/uk/rss.xml
        language: en
        section: uk
    article_hosts: [www.bbc.co.uk]
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="Duplicate source id"):
        load_sources_config(bad)


@pytest.mark.parametrize(
    "snippet,expected_msg",
    [
        ("trust_weight: 1.5", "trust_weight"),
        ("country: uk", "country"),
        ("article_hosts: [https://www.bbc.com]", "bare hostname"),
        ("feeds: []", "feeds"),
    ],
)
def test_invalid_source_fields_rejected(tmp_path: Path, snippet: str, expected_msg: str):
    feeds_val = "\n      - url: https://feeds.bbci.co.uk/news/world/rss.xml\n        language: en\n        section: world"
    base = {
        "id": "bbc",
        "name": "BBC",
        "homepage": "https://www.bbc.com",
        "country": "GB",
        "feeds": feeds_val,
        "article_hosts": "[www.bbc.com]",
        "trust_weight": "0.9",
    }
    key, val = snippet.split(":", 1)
    base[key.strip()] = val.strip()

    content = f"""
sources:
  - id: {base['id']}
    name: {base['name']}
    homepage: {base['homepage']}
    country: {base['country']}
    feeds: {base['feeds']}
    article_hosts: {base['article_hosts']}
    trust_weight: {base['trust_weight']}
"""
    bad = tmp_path / "sources.yaml"
    bad.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError, match=expected_msg):
        load_sources_config(bad)


def test_sync_sources_preserves_runtime_state_columns():
    cfg = load_sources_config(REPO_ROOT / "config" / "sources.yaml")
    conn = MagicMock()
    cur = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur

    count = sync_sources(conn, cfg)
    assert count == len(cfg.sources)

    executed_sqls = [call.args[0] for call in cur.execute.call_args_list]
    upsert_sqls = [sql for sql in executed_sqls if "INSERT INTO sources" in sql]
    assert len(upsert_sqls) == len(cfg.sources)

    update_clause = upsert_sqls[0].split("DO UPDATE SET", 1)[1]
    for runtime_col in ("etag", "last_modified", "last_poll_at", "consecutive_failures"):
        assert runtime_col not in update_clause
