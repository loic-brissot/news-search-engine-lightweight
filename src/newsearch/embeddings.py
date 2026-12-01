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
