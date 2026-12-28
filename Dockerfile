FROM python:3.12-slim

LABEL org.opencontainers.image.source="https://github.com/SylarAtomic/internet-monitor" \
      org.opencontainers.image.description="Lightweight self-hosted internet connection monitor with 3-layer outage diagnosis and SQLite history" \
      org.opencontainers.image.licenses="MIT"

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY pyproject.toml README.md ./
COPY internet_monitor/ ./internet_monitor/
RUN pip install --no-cache-dir --no-deps .

ARG APP_VERSION=dev
ENV APP_VERSION=$APP_VERSION

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=3s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8080/healthz').status==200 else 1)"

# Single worker only: the probe collector runs inside this process (monitor.py).
CMD ["uvicorn", "internet_monitor.app:app", "--host", "0.0.0.0", "--port", "8080"]
