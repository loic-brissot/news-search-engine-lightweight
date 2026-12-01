import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException

from newsearch.config import load_sources_config, sync_sources
from newsearch.db import get_connection
from newsearch.embeddings import load_embedding_model, verify_embedding_model
from newsearch.migrations import run_migrations
from newsearch.settings import Settings, get_settings

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings: Settings = get_settings()
    sources_cfg = load_sources_config(settings.config_path)

    with get_connection(settings.database_url) as conn:
        applied = run_migrations(conn, settings.migrations_dir)
        synced = sync_sources(conn, sources_cfg)
        logger.info("API startup: applied=%s synced_sources=%d", applied, synced)

    model = load_embedding_model(settings.embedding_model)
    dim = verify_embedding_model(model)
    logger.info("Embedding model verified offline-ready (dim=%d)", dim)

    app.state.settings = settings
    app.state.model = model
    yield


app = FastAPI(title="News Search Engine", version="0.1.0", lifespan=lifespan)


@app.get("/health")
def health() -> dict:
    settings: Settings = app.state.settings
    model = getattr(app.state, "model", None)
    if model is None:
        raise HTTPException(status_code=503, detail="Embedding model not loaded")

    try:
        with get_connection(settings.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM sources WHERE enabled = true")
                enabled_sources = cur.fetchone()[0]
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Database unavailable: {exc}") from exc

    return {
        "status": "ok",
        "db": "ok",
        "model": settings.embedding_model,
        "enabled_sources": enabled_sources,
    }
