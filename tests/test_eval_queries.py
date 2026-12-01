import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from newsearch.eval.queries import EvalQueriesFile, load_eval_queries

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_eval_queries_yaml_valid_and_covers_all_categories():
    queries_file = load_eval_queries(REPO_ROOT / "eval" / "queries.yaml")
    assert 10 <= len(queries_file.queries) <= 20

    categories = {q.category for q in queries_file.queries}
    assert {
        "entity",
        "topic",
        "recent_event",
        "fr",
        "de",
        "cross_language",
        "filtered",
    }.issubset(categories)

    languages = {q.language for q in queries_file.queries}
    assert {"en", "fr", "de"}.issubset(languages)

    assert any(q.freshness == "high" for q in queries_file.queries)
    assert any(q.filters.lang is not None for q in queries_file.queries)
    assert any(q.filters.sources is not None for q in queries_file.queries)
    assert any(q.filters.date_from is not None and q.filters.date_to is not None for q in queries_file.queries)


def test_eval_queries_json_loading(tmp_path: Path):
    payload = {
        "queries": [
            {
                "id": "q1",
                "q": "climate policy",
                "category": "topic",
                "language": "en",
            }
        ]
    }
    json_path = tmp_path / "queries.json"
    json_path.write_text(json.dumps(payload), encoding="utf-8")

    loaded = load_eval_queries(json_path)
    assert len(loaded.queries) == 1
    assert loaded.queries[0].id == "q1"
    assert loaded.queries[0].freshness == "normal"


def test_eval_queries_rejects_duplicate_ids():
    with pytest.raises(ValidationError, match="Duplicate eval query id"):
        EvalQueriesFile.model_validate(
            {
                "queries": [
                    {"id": "dup", "q": "one", "category": "topic", "language": "en"},
                    {"id": "dup", "q": "two", "category": "entity", "language": "en"},
                ]
            }
        )


def test_eval_queries_rejects_invalid_date_range():
    with pytest.raises(ValidationError, match="'from' must be <= 'to'"):
        EvalQueriesFile.model_validate(
            {
                "queries": [
                    {
                        "id": "bad_range",
                        "q": "energy",
                        "category": "filtered",
                        "language": "en",
                        "filters": {
                            "from": "2026-12-10T00:00:00Z",
                            "to": "2026-12-01T00:00:00Z",
                        },
                    }
                ]
            }
        )
