# Test runner: Python + the bots + the controller. Runs inside LiveKit's network namespace
# (see docker-compose.yml), so ws://localhost:7880 and the server's 127.0.0.1 ICE candidates work
# exactly as they do on the host.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project
COPY . .
RUN uv sync --frozen

CMD ["python", "-m", "pytest", "-q"]
