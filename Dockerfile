FROM python:3.11-slim

# Install uv for fast Python package execution
RUN pip install uv

WORKDIR /app

# Copy the local source so the image contains the migrated (mcp 2.x) code,
# instead of pulling the published pytidb release from PyPI.
COPY pyproject.toml README.md ./
COPY pytidb ./pytidb

# Install the local pytidb with the mcp extra.
RUN uv pip install --system ".[mcp]"

EXPOSE 8080

ENTRYPOINT ["yomo-mcp-server", "--transport", "streamable-http", "--port", "8080", "--host", "0.0.0.0"]
