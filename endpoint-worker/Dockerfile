# syntax=docker/dockerfile:1

FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp

# Unprivileged runtime user (same uid as the MCP and admin images).
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /tmp app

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

# The ECS task runs with a read-only root filesystem; /tmp is the only writable
# path (the health check's /tmp/heartbeat lives there). Fargate copies the
# ownership of a VOLUME path into the task's scratch volume, so the
# unprivileged user can write there.
RUN chown 10001:10001 /tmp && chmod 1777 /tmp
VOLUME ["/tmp"]

USER 10001:10001
ENTRYPOINT ["python", "-m", "endpoint_worker"]
