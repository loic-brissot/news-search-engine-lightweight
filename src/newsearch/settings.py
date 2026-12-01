from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="", extra="ignore")

    database_url: str = "postgresql://newsearch:newsearch@localhost:5432/newsearch"
    config_path: Path = Path("config/sources.yaml")
    migrations_dir: Path = Path("migrations")
    raw_archive_dir: Path = Path("data/raw")
    embedding_model: str = "intfloat/multilingual-e5-small"


def get_settings() -> Settings:
    return Settings()
