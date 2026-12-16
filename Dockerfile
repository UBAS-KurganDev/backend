# syntax=docker/dockerfile:1
FROM python:3.14-slim-bookworm AS dependency-builder

COPY --from=ghcr.io/astral-sh/uv:0.12.3 /uv /usr/local/bin/uv

ENV UV_PYTHON_DOWNLOADS=0 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy

WORKDIR /build
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

FROM dependency-builder AS application-builder

COPY README.md ./
COPY src ./src
RUN uv build --wheel --no-sources --out-dir /wheels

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
ARG UBAS_AGENT_HEADLESS=true
RUN case "$UBAS_AGENT_HEADLESS" in \
        true) set -- --only-shell ;; \
        false) set -- ;; \
        *) exit 2 ;; \
    esac \
    && python -m playwright install --with-deps "$@" chromium \
    && rm -rf /var/lib/apt/lists/* \
    && chmod -R a+rX /opt/playwright

FROM browser-runtime AS runtime
LABEL org.ubas.request-window-snapshot="1"

COPY --from=application-builder /wheels/ /tmp/wheels/
RUN /usr/local/bin/python -m pip --python /opt/venv install --no-deps --no-index /tmp/wheels/*.whl \
    && rm -rf /tmp/wheels
COPY docker/entrypoint.py /app/docker-entrypoint.py
COPY compose.yaml /opt/ubas-deployment/compose.yaml
COPY config/planner.json /opt/ubas-deployment/planner.json
COPY scripts/deploy-production.sh /opt/ubas-deployment/deploy-production.sh
COPY scripts/poll-production.sh /opt/ubas-deployment/poll-production.sh

USER ubas
EXPOSE 8000

ENTRYPOINT ["python", "/app/docker-entrypoint.py"]
CMD ["--migrate", "uvicorn", "ubas_backend.main:app", "--host", "0.0.0.0", "--port", "8000"]
