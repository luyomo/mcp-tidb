FROM node:22-alpine AS frontend

WORKDIR /build
COPY admin-web/frontend/package.json admin-web/frontend/package-lock.json ./
RUN npm ci
COPY admin-web/frontend/ ./
RUN npm run build

FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /nonexistent app

WORKDIR /srv/tidb-mcp
COPY pyproject.toml README.md ./
COPY pytidb ./pytidb
COPY admin-web/backend ./admin-web/backend
# Install the MCP server package from the copied source first so that the admin
# backend's `pytidb[mcp]` requirement below is satisfied locally instead of being
# fetched from PyPI.
RUN pip install --no-cache-dir ".[mcp]"
# The admin backend's pyproject.toml is the source of truth for its dependencies;
# install from it rather than repeating the dependency list by hand.
RUN pip install --no-cache-dir ./admin-web/backend
COPY --from=frontend /build/dist ./admin-web/frontend/dist

USER 10001:10001
WORKDIR /srv/tidb-mcp/admin-web/backend
EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
