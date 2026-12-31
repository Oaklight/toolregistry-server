# syntax=docker/dockerfile:1
#
# Base image for toolregistry-server and for the tool servers built on it
# (toolregistry-hub, bashtool, filewright, polyseek, ...).
#
# The image keeps pip, so a downstream image can inherit from it and install
# its own package.  Build as root, then switch back to appuser:
#
#   FROM oaklight/toolregistry-server:0.13.0
#   USER root
#   RUN pip install --no-cache-dir "toolregistry-hub[server]==0.14.0"
#   USER appuser
#   CMD ["toolregistry-hub", "gateway", "--config", "/config/config.yaml", \
#        "--host=0.0.0.0", "--port=8000"]
#
# Keep the default USER appuser: the image runs unprivileged by default.

ARG PYTHON_VERSION=3.12
ARG REGISTRY_MIRROR
FROM ${REGISTRY_MIRROR:-docker.io}/python:${PYTHON_VERSION}-slim AS base

# PyPI configuration
ARG PYPI_MIRROR
ARG EXTRA_INDEX_URL
# Install source: local wheel or PyPI
ARG LOCAL_WHEEL
ARG PACKAGE_VERSION

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

ARG UID=10001
RUN adduser \
    --disabled-password \
    --gecos "" \
    --uid "${UID}" \
    appuser

RUN mkdir -p /tmp/dist/

# Copy only dist/ for local wheels (never COPY the full tree).
COPY dist/ /tmp/dist/

# Install the package with all extras.
# When EXTRA_INDEX_URL is set (e.g. Test PyPI), install the package itself
# with --no-deps first, then install deps from regular PyPI only. This avoids
# pulling broken transitive dependencies from Test PyPI.
RUN PIP_FLAGS="--no-cache-dir"; \
    if [ -n "$PYPI_MIRROR" ]; then \
        PIP_FLAGS="$PIP_FLAGS -i $PYPI_MIRROR"; \
    fi; \
    if [ -n "$LOCAL_WHEEL" ] && [ -f "/tmp/dist/$LOCAL_WHEEL" ]; then \
        # Pre-install any extra local wheels (e.g. unreleased dependencies) \
        for whl in /tmp/dist/*.whl; do \
            [ -e "$whl" ] || continue; \
            case "$(basename "$whl")" in \
                "${LOCAL_WHEEL}") ;; \
                *) pip install $PIP_FLAGS "$whl" 2>/dev/null || true ;; \
            esac; \
        done; \
        echo "Installing from local wheel: $LOCAL_WHEEL"; \
        pip install $PIP_FLAGS "/tmp/dist/${LOCAL_WHEEL}[all]"; \
    elif [ -n "$EXTRA_INDEX_URL" ] && [ -n "$PACKAGE_VERSION" ]; then \
        echo "Installing toolregistry-server==$PACKAGE_VERSION from $EXTRA_INDEX_URL (no-deps)"; \
        pip install $PIP_FLAGS --extra-index-url "$EXTRA_INDEX_URL" --no-deps \
            "toolregistry-server[all]==$PACKAGE_VERSION"; \
        echo "Installing dependencies from PyPI"; \
        pip install $PIP_FLAGS "toolregistry-server[all]==$PACKAGE_VERSION"; \
    elif [ -n "$PACKAGE_VERSION" ]; then \
        echo "Installing toolregistry-server[all]==$PACKAGE_VERSION"; \
        pip install $PIP_FLAGS "toolregistry-server[all]==$PACKAGE_VERSION"; \
    else \
        echo "Installing latest toolregistry-server[all] from PyPI"; \
        pip install $PIP_FLAGS "toolregistry-server[all]"; \
    fi && \
    rm -rf /tmp/dist/

# Config and writable state live on one volume: config.yaml, the key store,
# OAuth client tokens under /config/state and managed environments.
COPY --chown=appuser:appuser docker/config.example.yaml /config/config.yaml
RUN mkdir -p /config/state && chown -R appuser:appuser /config
VOLUME /config
ENV XDG_STATE_HOME=/config/state

USER appuser

EXPOSE 8000

CMD ["toolregistry-server", "gateway", "--config", "/config/config.yaml", "--host=0.0.0.0", "--port=8000"]
