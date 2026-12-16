# syntax=docker/dockerfile:1

FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Install the root pytidb package (the worker reuses MetaStore).
COPY pytidb /tmp/pytidb/pytidb
COPY pyproject.toml /tmp/pytidb/pyproject.toml

RUN pip install --no-cache-dir /tmp/pytidb && rm -rf /tmp/pytidb

# Install the worker package and its dependencies.
COPY endpoint-worker /app/endpoint-worker
RUN pip install --no-cache-dir boto3 && \
    pip install --no-cache-dir --no-deps /app/endpoint-worker

ENTRYPOINT ["python", "-m", "endpoint_worker"]
