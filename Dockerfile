# syntax=docker/dockerfile:1.7
# Multi-stage build: dependencies install into a virtualenv in the full image, and the slim
# runtime image receives only that virtualenv. No pip cache, build backend or debug symbols ship.
ARG BUILDER_IMAGE=python:3.13-trixie
ARG RUNTIME_IMAGE=python:3.13-slim-trixie

# ---- builder ------------------------------------------------------------------------------
FROM ${BUILDER_IMAGE} AS builder
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
RUN python -m venv --without-pip /opt/venv

# 1) Dependencies only, behind a stub package, so this layer stays cached until they change.
COPY pyproject.toml README.md LICENSE ./
RUN --mount=type=cache,target=/root/.cache/pip \
    mkdir -p src/switchyard && touch src/switchyard/__init__.py \
    && pip --python /opt/venv/bin/python install . \
    && pip --python /opt/venv/bin/python uninstall -y switchyard

# 2) The gateway itself.
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/pip \
    pip --python /opt/venv/bin/python install --no-deps .

# 3) Strip native extensions, drop bundled test suites, precompile bytecode.
RUN find /opt/venv -name '*.so*' -type f -exec strip --strip-unneeded {} + \
    && find /opt/venv -depth -type d -name tests -path '*/site-packages/*' -exec rm -rf {} + \
    && /opt/venv/bin/python -m compileall -q -j 0 /opt/venv/lib

# ---- runtime ------------------------------------------------------------------------------
FROM ${RUNTIME_IMAGE} AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH="/opt/venv/bin:${PATH}" \
    SWITCHYARD_DATABASE_URL=sqlite:////data/switchyard.db
RUN useradd --create-home --uid 10001 switchyard \
    && mkdir /data && chown switchyard:switchyard /data
WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
USER switchyard
# Teams and keys live here when no PostgreSQL URL is given. Mount a volume to keep them.
VOLUME /data

EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --start-interval=1s --retries=5 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"]
CMD ["switchyard", "serve", "--host", "0.0.0.0", "--port", "8000"]
