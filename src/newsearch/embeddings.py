import logging
import os

from sentence_transformers import SentenceTransformer

logger = logging.getLogger(__name__)

DEFAULT_MODEL_NAME = "intfloat/multilingual-e5-small"
EMBEDDING_DIM = 384


def load_embedding_model(model_name: str = DEFAULT_MODEL_NAME) -> SentenceTransformer:
    """Load the embedding model, respecting offline cache settings."""
    offline = os.environ.get("HF_HUB_OFFLINE", "0") == "1" or os.environ.get("TRANSFORMERS_OFFLINE", "0") == "1"
    logger.info("Loading embedding model %s (offline=%s)", model_name, offline)
    model = SentenceTransformer(model_name, local_files_only=offline)
    return model


def verify_embedding_model(model: SentenceTransformer) -> int:
    """Run a quick encoding check and return embedding dimension."""
    vec = model.encode("query: health check", normalize_embeddings=True)
    dim = int(len(vec))
    if dim != EMBEDDING_DIM:
        raise RuntimeError(f"Expected {EMBEDDING_DIM}-dim embedding, got {dim}")
    return dim


def format_passage(title: str, summary: str | None) -> str:
    """Format an article's title and summary with the E5 passage prefix (D21)."""
    clean_title = title.strip()
    clean_summary = (summary or "").strip()
    if clean_summary:
        return f"passage: {clean_title}. {clean_summary}"
    return f"passage: {clean_title}"


def format_query(q: str) -> str:
    """Format a search query with the E5 query prefix (D21)."""
    return f"query: {q.strip()}"


def embed_passage(model: SentenceTransformer, title: str, summary: str | None) -> list[float]:
    """Encode an article passage into a normalized 384-dim vector."""
    text = format_passage(title, summary)
    vec = model.encode(text, normalize_embeddings=True)
    return [float(x) for x in vec.tolist()]


def embed_query(model: SentenceTransformer, q: str) -> list[float]:
    """Encode a search query into a normalized 384-dim vector."""
    text = format_query(q)
    vec = model.encode(text, normalize_embeddings=True)
    return [float(x) for x in vec.tolist()]
