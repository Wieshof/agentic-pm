# agent-pm in a container. Built from the repository root:
#   docker compose -f deploy/compose.yaml build      (or: cd deploy && docker compose build)
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.11.7 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencies first, so code changes don't reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY README.md LICENSE ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

RUN useradd --create-home --uid 10001 agent \
    && mkdir -p /app/.agent-pm && chown agent /app/.agent-pm
USER agent

EXPOSE 8787
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/healthz', timeout=4)"

# team.yaml is mounted at /app/.agent-pm/team.yaml; secrets come from the environment.
CMD ["agent-pm", "run", "--host", "0.0.0.0", "--port", "8787"]
