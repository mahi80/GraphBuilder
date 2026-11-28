FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
RUN useradd --create-home --uid 10001 app
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /bin/uv

# dependencies first (cached layer), exactly as pinned in uv.lock; no dev tools in the image
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY graphbuilder ./graphbuilder
RUN uv sync --frozen --no-dev --no-editable && rm /bin/uv

ENV PATH="/app/.venv/bin:$PATH"
USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/api/health').status==200 else 1)"
# API: uvicorn. Worker: override CMD with ["python", "-m", "graphbuilder.worker"]
CMD ["uvicorn", "graphbuilder.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--workers", "2"]
