# syntax=docker/dockerfile:1

FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Install the root pytidb package with the [mcp] extras: the worker imports
# pytidb.ext.mcp.store, and that package also loads the MCP server modules.
# README.md is required by pyproject.toml (hatchling validates it).
COPY pytidb /tmp/pytidb/pytidb
COPY pyproject.toml README.md /tmp/pytidb/

RUN pip install --no-cache-dir "/tmp/pytidb[mcp]" && rm -rf /tmp/pytidb

# Install the worker package and its dependencies.
COPY endpoint-worker /app/endpoint-worker
RUN pip install --no-cache-dir boto3 && \
    pip install --no-cache-dir --no-deps /app/endpoint-worker

ENTRYPOINT ["python", "-m", "endpoint_worker"]
