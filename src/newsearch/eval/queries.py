from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

EvalCategory = Literal[
    "entity",
    "topic",
    "recent_event",
    "fr",
    "de",
    "cross_language",
    "filtered",
]
FreshnessLevel = Literal["off", "normal", "high"]


class EvalQueryFilters(BaseModel):
    """Optional structured filters attached to an evaluation query (D19, D22)."""

    lang: str | None = None
    sources: list[str] | None = None
    date_from: datetime | None = Field(default=None, alias="from")
    date_to: datetime | None = Field(default=None, alias="to")

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def validate_date_range(self) -> EvalQueryFilters:
        if self.date_from is not None and self.date_to is not None:
            if self.date_from > self.date_to:
                raise ValueError("'from' must be <= 'to'")
        return self


class EvalQuery(BaseModel):
    """Single evaluation query definition."""

    id: str = Field(min_length=1)
    q: str = Field(min_length=1)
    category: EvalCategory
    language: str = Field(min_length=2, max_length=10)
    freshness: FreshnessLevel = "normal"
    filters: EvalQueryFilters = Field(default_factory=EvalQueryFilters)
    notes: str | None = None


class EvalQueriesFile(BaseModel):
    """Root schema for eval/queries.yaml or eval/queries.json."""

    queries: list[EvalQuery] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_unique_ids(self) -> EvalQueriesFile:
        seen: set[str] = set()
        for item in self.queries:
            if item.id in seen:
                raise ValueError(f"Duplicate eval query id: {item.id}")
            seen.add(item.id)
        return self


def load_eval_queries(path: Path) -> EvalQueriesFile:
    """Load and validate evaluation queries from a YAML or JSON file."""
    raw_text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        data = json.loads(raw_text)
    else:
        data = yaml.safe_load(raw_text)
    return EvalQueriesFile.model_validate(data)
