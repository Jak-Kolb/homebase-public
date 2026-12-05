# homebase, hub only. Build: docker compose -f deploy/docker-compose.yml up --build
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
RUN pip install --no-cache-dir uv==0.12.2 \
    && useradd --create-home --uid 10001 homebase

WORKDIR /app
COPY hub/pyproject.toml hub/uv.lock hub/README.md hub/
RUN cd hub && uv sync --frozen --no-dev --no-install-project
COPY hub/ hub/
COPY examples/ examples/
COPY docs/agent-instructions.example.md docs/
# Keep an editable install so Path(__file__).parents[2]/static resolves to
# /app/hub/static. Make /app world-readable: a 077 umask on the build
# context would otherwise leave src/ as root-only.
RUN cd hub && uv sync --frozen --no-dev \
    && chmod -R a+rX /app

# The data folder is a volume owned by the unprivileged user; the hub keeps it at 0700.
RUN mkdir -p /data && chown homebase:homebase /data && chmod 700 /data
USER homebase
ENV HOMEBASE_DATA_DIR=/data \
    HOMEBASE_BIND=0.0.0.0 \
    HOMEBASE_PORT=8080 \
    HOMEBASE_ALLOWED_HOSTS=127.0.0.1,localhost \
    HOMEBASE_CONTAINER=1
VOLUME ["/data"]
EXPOSE 8080
WORKDIR /app/hub
CMD [".venv/bin/python", "-m", "homebase"]
