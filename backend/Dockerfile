FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Keep the virtualenv outside /app. `docker-compose.dev.yml` bind-mounts the
# host's ./backend onto /app for autoreload, and a mount over /app would
# otherwise hide /app/.venv and leave every service unable to start.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY . .
RUN uv sync --frozen --no-dev
EXPOSE 8000
CMD ["sh", "-c", "uv run --no-dev alembic upgrade head && uv run --no-dev uvicorn --factory paperbull.api.app:create_app --host 0.0.0.0 --port 8000"]
