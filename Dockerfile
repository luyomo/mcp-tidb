FROM python:3.11-slim

# Install uv for fast Python package execution
RUN pip install uv

# Install pytidb with mcp extras
RUN uv pip install --system "pytidb[mcp]"

EXPOSE 8080

ENTRYPOINT ["tidb-mcp-server", "--transport", "sse", "--port", "8080", "--host", "0.0.0.0"]
