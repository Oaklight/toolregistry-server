DOCKER_REPO = oaklight/toolregistry-server
VERSION := $(shell sed -n 's/^__version__ = "\(.*\)"/\1/p' ../src/toolregistry_server/__init__.py | head -1)

# Optional variables
MIRROR ?=
REGISTRY_MIRROR ?=
WHEEL ?=

.PHONY: build push help

build:
	@mkdir -p ../dist
	@echo "Building Docker image $(DOCKER_REPO):$(VERSION)..."
	@BUILD_ARGS="--build-arg PACKAGE_VERSION=$(VERSION)"; \
	if [ -n "$(MIRROR)" ]; then \
		echo "Using PyPI mirror: $(MIRROR)"; \
		BUILD_ARGS="$$BUILD_ARGS --build-arg PYPI_MIRROR=$(MIRROR)"; \
	fi; \
	if [ -n "$(REGISTRY_MIRROR)" ]; then \
		echo "Using registry mirror: $(REGISTRY_MIRROR)"; \
		BUILD_ARGS="$$BUILD_ARGS --build-arg REGISTRY_MIRROR=$(REGISTRY_MIRROR)"; \
	fi; \
	if [ -n "$(WHEEL)" ]; then \
		echo "Using local wheel: $(WHEEL)"; \
		BUILD_ARGS="$$BUILD_ARGS --build-arg LOCAL_WHEEL=$(WHEEL)"; \
	fi; \
	docker build -f Dockerfile $$BUILD_ARGS -t $(DOCKER_REPO):$(VERSION) -t $(DOCKER_REPO):latest ..
	@echo "Docker image built successfully."

push:
	@echo "Pushing Docker images $(DOCKER_REPO):$(VERSION) and $(DOCKER_REPO):latest..."
	docker push $(DOCKER_REPO):$(VERSION)
	docker push $(DOCKER_REPO):latest
	@echo "Docker images pushed successfully."

help:
	@echo "Available targets:"
	@echo ""
	@echo "  build  - Build Docker image"
	@echo "  push   - Push Docker image to registry"
	@echo "  help   - Show this help message"
	@echo ""
	@echo "Usage examples:"
	@echo "  make build                                              # Build with default PyPI"
	@echo "  make build MIRROR=https://pypi.tuna.tsinghua.edu.cn/simple"
	@echo "  make build WHEEL=toolregistry_server-0.13.0-py3-none-any.whl  # Use a local wheel in ../dist"
	@echo ""
	@echo "Variables:"
	@echo "  MIRROR=<url>          - Specify PyPI mirror URL"
	@echo "  REGISTRY_MIRROR=<host> - Specify base image registry mirror"
	@echo "  WHEEL=<file>          - Install a local wheel from ../dist instead of PyPI"
