FROM python:3.13-slim

WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" \
    HOME=/data \
    PYTHONDONTWRITEBYTECODE=1

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
COPY deploy/manifest_metadata.py deploy/metric_registry_sources.py deploy/metadata_source_broker.py ./deploy/
RUN --mount=from=ghcr.io/astral-sh/uv:0.13.4,source=/uv,target=/usr/local/bin/uv \
    UV_LINK_MODE=copy uv sync --locked --no-dev --extra mcp --no-editable --no-cache \
    && install -d -m 0700 -o 1000 -g 1000 /data

USER 1000:1000
CMD ["samsung-re-health-mcp", "--transport", "streamable-http", "--host", "0.0.0.0", "--port", "80", "--allowed-host", "samsung-health", "--allow-records"]
