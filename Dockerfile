FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    HF_HOME=/app/.cache/huggingface \
    PYTHONUNBUFFERED=1

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Download embedding model at build time so runtime works offline (D21)
RUN uv run --no-sync python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('intfloat/multilingual-e5-small')"

COPY src ./src
COPY config ./config
COPY migrations ./migrations
RUN uv sync --frozen --no-dev

ENV HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1

CMD ["uv", "run", "--no-sync", "uvicorn", "newsearch.api:app", "--host", "0.0.0.0", "--port", "8000"]
