import json
import re
from pathlib import Path
from typing import Optional

import psycopg
import yaml
from pydantic import BaseModel, Field, HttpUrl, ValidationError, field_validator, model_validator

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
LANG_RE = re.compile(r"^[a-z]{2,3}$")
COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


class ConfigError(ValueError):
    """Raised when sources.yaml is missing, malformed, or fails validation."""


class FeedConfig(BaseModel):
    url: HttpUrl
    language: str
    section: str = Field(min_length=1)
    poll_interval: int = Field(default=600, ge=60)

    @field_validator("language")
    @classmethod
    def validate_language(cls, v: str) -> str:
        val = v.strip().lower()
        if not LANG_RE.match(val):
            raise ValueError(f"language must be a 2-3 letter lowercase ISO code, got {v!r}")
        return val


class UrlRulesConfig(BaseModel):
    strip_params: list[str] = Field(default_factory=list)
    keep_params: list[str] = Field(default_factory=list)


class SourceConfig(BaseModel):
    id: str
    name: str = Field(min_length=1)
    homepage: HttpUrl
    country: str
    feeds: list[FeedConfig] = Field(min_length=1)
    article_hosts: list[str] = Field(min_length=1)
    fetch_body: bool = True
    paywalled: bool = False
    trust_weight: float = Field(default=0.5, ge=0.0, le=1.0)
    url_rules: UrlRulesConfig = Field(default_factory=UrlRulesConfig)
    min_delay_seconds: Optional[int] = Field(default=None, ge=1)
    enabled: bool = True

    @field_validator("id")
    @classmethod
    def validate_id(cls, v: str) -> str:
        if not SLUG_RE.match(v):
            raise ValueError(f"source id must be a lowercase slug matching ^[a-z0-9][a-z0-9_-]*$, got {v!r}")
        return v

    @field_validator("country")
    @classmethod
    def validate_country(cls, v: str) -> str:
        if not COUNTRY_RE.match(v):
            raise ValueError(f"country must be a 2-letter uppercase ISO code, got {v!r}")
        return v

    @field_validator("article_hosts")
    @classmethod
    def validate_article_hosts(cls, hosts: list[str]) -> list[str]:
        cleaned: list[str] = []
        for h in hosts:
            host = h.strip().lower()
            if not HOST_RE.match(host):
                raise ValueError(
                    f"article_hosts entry {h!r} must be a bare hostname (e.g. 'www.bbc.com'), without scheme or path"
                )
            if host not in cleaned:
                cleaned.append(host)
        return cleaned


class SourcesFileConfig(BaseModel):
    sources: list[SourceConfig] = Field(min_length=1)

    @model_validator(mode="after")
    def check_unique_source_ids(self) -> "SourcesFileConfig":
        seen: set[str] = set()
        dupes: list[str] = []
        for src in self.sources:
            if src.id in seen:
                dupes.append(src.id)
            seen.add(src.id)
        if dupes:
            raise ValueError(f"Duplicate source id(s): {', '.join(dupes)}")
        return self


def load_sources_config(path: Path) -> SourcesFileConfig:
    if not path.exists():
        raise ConfigError(f"Sources config file not found: {path}")

    try:
        raw_text = path.read_text(encoding="utf-8")
        data = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML syntax in {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ConfigError(f"Invalid sources config in {path}: top-level YAML value must be a mapping")

    try:
        return SourcesFileConfig.model_validate(data)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(loc) for loc in err['loc'])}: {err['msg']}"
            for err in exc.errors()
        )
        raise ConfigError(f"Invalid sources config in {path}: {details}") from exc


def sync_sources(conn: psycopg.Connection, config: SourcesFileConfig) -> int:
    """Idempotently upsert source definitions into Postgres without overwriting runtime state."""
    upsert_sql = """
        INSERT INTO sources (
            source_id,
            name,
            homepage,
            country,
            feeds,
            article_hosts,
            fetch_body,
            paywalled,
            trust_weight,
            url_rules,
            min_delay_seconds,
            enabled
        )
        VALUES (
            %(source_id)s,
            %(name)s,
            %(homepage)s,
            %(country)s,
            %(feeds)s::jsonb,
            %(article_hosts)s,
            %(fetch_body)s,
            %(paywalled)s,
            %(trust_weight)s,
            %(url_rules)s::jsonb,
            %(min_delay_seconds)s,
            %(enabled)s
        )
        ON CONFLICT (source_id) DO UPDATE SET
            name = EXCLUDED.name,
            homepage = EXCLUDED.homepage,
            country = EXCLUDED.country,
            feeds = EXCLUDED.feeds,
            article_hosts = EXCLUDED.article_hosts,
            fetch_body = EXCLUDED.fetch_body,
            paywalled = EXCLUDED.paywalled,
            trust_weight = EXCLUDED.trust_weight,
            url_rules = EXCLUDED.url_rules,
            min_delay_seconds = EXCLUDED.min_delay_seconds,
            enabled = EXCLUDED.enabled,
            updated_at = now()
    """

    host_sql = """
        INSERT INTO hosts (host)
        VALUES (%s)
        ON CONFLICT (host) DO NOTHING
    """

    with conn.transaction():
        with conn.cursor() as cur:
            for src in config.sources:
                feeds_json = json.dumps(
                    [
                        {
                            "url": str(f.url),
                            "language": f.language,
                            "section": f.section,
                            "poll_interval": f.poll_interval,
                        }
                        for f in src.feeds
                    ]
                )
                url_rules_json = json.dumps(src.url_rules.model_dump())
                cur.execute(
                    upsert_sql,
                    {
                        "source_id": src.id,
                        "name": src.name,
                        "homepage": str(src.homepage),
                        "country": src.country,
                        "feeds": feeds_json,
                        "article_hosts": src.article_hosts,
                        "fetch_body": src.fetch_body,
                        "paywalled": src.paywalled,
                        "trust_weight": src.trust_weight,
                        "url_rules": url_rules_json,
                        "min_delay_seconds": src.min_delay_seconds,
                        "enabled": src.enabled,
                    },
                )
                for host in src.article_hosts:
                    cur.execute(host_sql, (host,))

    return len(config.sources)
