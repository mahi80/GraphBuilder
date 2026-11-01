FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
RUN useradd --create-home --uid 10001 app

COPY pyproject.toml ./
COPY graphbuilder ./graphbuilder
RUN pip install --upgrade pip && pip install .

USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/api/health').status==200 else 1)"
# API: uvicorn. Worker: override CMD with ["python", "-m", "graphbuilder.worker"]
CMD ["uvicorn", "graphbuilder.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--workers", "2"]
