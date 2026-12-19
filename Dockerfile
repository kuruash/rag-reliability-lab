# Reproducible backend image for API, dispatcher, worker, and CLI processes.
FROM python:3.12-slim AS build

ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
RUN pip install --no-cache-dir uv==0.13.7
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
COPY alembic ./alembic
COPY alembic.ini ./
RUN uv sync --locked --no-dev

FROM python:3.12-slim
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN addgroup --system app && adduser --system --ingroup app app
COPY --from=build --chown=app:app /app/.venv /app/.venv
COPY --from=build --chown=app:app /app/src /app/src
COPY --from=build --chown=app:app /app/alembic /app/alembic
COPY --from=build --chown=app:app /app/alembic.ini /app/alembic.ini
ENV HF_HOME=/var/cache/rag-model
RUN install -d -o app -g app /var/cache/rag-model
USER app
EXPOSE 8000
CMD ["python", "-m", "rag_lab.entrypoint"]
