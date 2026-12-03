# syntax=docker/dockerfile:1
FROM python:3.14-slim-bookworm AS dependency-builder

COPY --from=ghcr.io/astral-sh/uv:0.12.3 /uv /usr/local/bin/uv

ENV UV_PYTHON_DOWNLOADS=0 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy

WORKDIR /build
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project

FROM dependency-builder AS application-builder

COPY src ./src
RUN uv sync --locked --no-dev --no-editable

FROM python:3.14-slim-bookworm AS browser-runtime

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/playwright

RUN groupadd --gid 10001 ubas \
    && useradd --uid 10001 --gid ubas --create-home \
        --shell /usr/sbin/nologin ubas

WORKDIR /app
COPY --from=dependency-builder /opt/venv /opt/venv
RUN python -m playwright install --with-deps chromium \
    && chmod -R a+rX /opt/playwright

FROM browser-runtime AS runtime

COPY --from=application-builder /opt/venv /opt/venv
COPY docker/entrypoint.py /app/docker-entrypoint.py
COPY compose.yaml /opt/ubas-deployment/compose.yaml
COPY config/planner.json /opt/ubas-deployment/planner.json
COPY scripts/deploy-production.sh /opt/ubas-deployment/deploy-production.sh
COPY scripts/poll-production.sh /opt/ubas-deployment/poll-production.sh

USER ubas
EXPOSE 8000

ENTRYPOINT ["python", "/app/docker-entrypoint.py"]
CMD ["--migrate", "uvicorn", "ubas_backend.main:app", "--host", "0.0.0.0", "--port", "8000"]
