FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp

# Unprivileged runtime user (same uid as the admin and worker images).
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /tmp app

# Install uv for fast Python package execution
RUN pip install uv

WORKDIR /app

# Copy the local source so the image contains the migrated (mcp 2.x) code,
# instead of pulling the published pytidb release from PyPI.
COPY pyproject.toml README.md ./
COPY pytidb ./pytidb

# Install the local pytidb with the mcp extra.
RUN uv pip install --system ".[mcp]"

# The ECS task runs with a read-only root filesystem; /tmp is the only writable
# path. Fargate copies the ownership of a VOLUME path into the task's scratch
# volume, so the unprivileged user can write there.
RUN chown 10001:10001 /tmp && chmod 1777 /tmp
VOLUME ["/tmp"]

USER 10001:10001
EXPOSE 8080

ENTRYPOINT ["yomo-mcp-server", "--transport", "streamable-http", "--port", "8080", "--host", "0.0.0.0"]
