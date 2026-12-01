from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from newsearch.eval.label import (
    format_candidate_prompt,
    label_pool,
    load_labels,
    pool_from_results,
)
from newsearch.eval.queries import EvalQuery
from newsearch.schema import SearchResult, SearchResultSource


def _make_result(aid, title: str, source_id: str = "bbc") -> SearchResult:
    return SearchResult(
        id=aid,
        title=title,
        url=f"https://example.com/{aid}",
        source=SearchResultSource(id=source_id, name=source_id.upper()),
        published_at=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
        published_at_source="feed",
        language="en",
        summary=f"Summary for {title}",
        matched_in=["title"],
        body_indexed=False,
        score=0.03,
    )


def test_pool_from_results_deduplicates_top5_per_config():
    q = EvalQuery(id="q1", q="energy", category="topic", language="en")
    shared_id = uuid4()
    lex_only_id = uuid4()
    sem_only_id = uuid4()
    extra_ids = [uuid4() for _ in range(6)]

    results_by_cfg = {
        "q1": {
            "hybrid": [_make_result(shared_id, "Shared Article")] + [
                _make_result(eid, f"H{i}") for i, eid in enumerate(extra_ids[:4])
            ] + [_make_result(extra_ids[5], "Should be cut at top 5")],
            "lexical": [_make_result(shared_id, "Shared Article"), _make_result(lex_only_id, "Lex Only")],
            "semantic": [_make_result(sem_only_id, "Sem Only")],
        }
    }

    pooled = pool_from_results([q], results_by_cfg, top_k=5)
    pooled_ids = [c.article_id for c in pooled]
    assert shared_id in pooled_ids
    assert lex_only_id in pooled_ids
    assert sem_only_id in pooled_ids
    assert extra_ids[5] not in pooled_ids
    assert len(pooled_ids) == len(set(pooled_ids))

    shared_candidate = next(c for c in pooled if c.article_id == shared_id)
    assert shared_candidate.retrieved_by == ["hybrid", "lexical"]


def test_label_pool_records_grades_and_resumes(tmp_path: Path):
    q = EvalQuery(id="q1", q="energy", category="topic", language="en")
    a1, a2, a3 = uuid4(), uuid4(), uuid4()
    pooled = pool_from_results(
        [q],
        {
            "q1": {
                "hybrid": [
                    _make_result(a1, "Grid investment rises", "bbc"),
                    _make_result(a2, "Solar output hits record", "dw"),
                    _make_result(a3, "Unrelated sports score", "france24"),
                ]
            }
        },
        top_k=5,
    )

    prompt_text = format_candidate_prompt(pooled[0], index=1, total=3)
    assert "Grid investment rises" in prompt_text
    assert "BBC (bbc)" in prompt_text
    assert "Summary for Grid investment rises" in prompt_text

    as_of = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    labels_path = tmp_path / "labels.json"

    # First session: invalid input -> retry -> grade 2, skip a2, quit before a3
    answers_1 = iter(["invalid", "2", "s", "q"])
    outputs_1: list[str] = []
    res1 = label_pool(
        pooled,
        labels_path,
        as_of=as_of,
        input_fn=lambda _: next(answers_1),
        output_fn=outputs_1.append,
    )
    assert len(res1.labels) == 1
    assert res1.labels[0].article_id == a1
    assert res1.labels[0].grade == 2
    assert any("Invalid input" in msg for msg in outputs_1)

    # Second session: resumes with a2 and a3 only
    answers_2 = iter(["1", "0"])
    res2 = label_pool(
        pooled,
        labels_path,
        as_of=as_of,
        input_fn=lambda _: next(answers_2),
        output_fn=lambda _: None,
    )
    assert len(res2.labels) == 3
    grades_by_id = {lbl.article_id: lbl.grade for lbl in res2.labels}
    assert grades_by_id == {a1: 2, a2: 1, a3: 0}

    loaded = load_labels(labels_path)
    assert loaded is not None
    assert loaded.as_of == as_of
    assert len(loaded.labels) == 3
