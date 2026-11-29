.PHONY: install
install:
	@pip install uv
	@uv sync

.PHONY: install_dev
install_dev:
	@uv sync --all-extras --dev

.PHONY: lint
lint:
	@PYTHONPATH=$(PWD) uv tool run ruff check

.PHONY: format
format:
	@PYTHONPATH=$(PWD) uv tool run ruff format

.PHONY: test
test:
	@echo "Running tests..."
	@PYTHONPATH=$(PWD) uv run pytest tests --durations=10 -v

.PHONY: build
build:
	@PYTHONPATH=$(PWD) uv build

.PHONY: publish
publish:
	@uv publish

# Docker image for the MCP server. Build a specific release with:
#   make docker_build VERSION=v1.0.4
VERSION ?= latest

.PHONY: docker_build
docker_build:
	docker build -t emaxchou/tidb-lake-mcp:$(VERSION) .
