# Hackspace Till server. Build: docker build -t till-server .
FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_DEV=1 \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencies first, so that a source change does not reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project

COPY README.md ./
COPY src ./src
RUN uv sync --locked --no-editable

RUN useradd --system --uid 10001 --user-group till \
    && install -d -o till -g till /data
USER till

ENV PATH="/app/.venv/bin:$PATH" \
    TILL_DB_PATH=/data/till-server.db \
    TILL_BIND=0.0.0.0:8000
VOLUME /data
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"]

# The exec form makes till-server PID 1, so `docker stop` shuts it down cleanly.
ENTRYPOINT ["till-server"]
CMD ["serve"]
