FROM ghcr.io/astral-sh/uv:0.11.7 AS uv
FROM python:3.11-slim AS build
WORKDIR /app
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --extra azure --no-dev --no-install-project --no-cache

FROM python:3.11-slim AS runtime
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY api.py agents.py cosmos_storage.py debate.py graph.py pdf_export.py providers.py rate_limiter.py results.py sessions.py spending.py storage.py telemetry.py verdict.py ./
COPY web/ ./web/
USER 10001:10001
EXPOSE 8080

FROM runtime AS verification
COPY deploy/verify_azure.py ./
CMD ["/app/.venv/bin/python", "-m", "uvicorn", "verify_azure:app", "--host", "0.0.0.0", "--port", "8080", "--no-proxy-headers", "--no-access-log"]

FROM runtime AS production
CMD ["/app/.venv/bin/python", "-m", "uvicorn", "api:app", "--host", "0.0.0.0", "--port", "8080", "--no-proxy-headers", "--no-access-log"]
