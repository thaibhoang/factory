# factory sandbox image: Python (as docker/python) + Node, for a Python repo with a TypeScript UI in `ui/`.
ARG PY_IMAGE=python:3.12-slim
ARG NODE_IMAGE=node:24-slim
FROM ${NODE_IMAGE} AS node
FROM ${PY_IMAGE}
RUN pip install --no-cache-dir ruff mypy pytest uv \
 && apt-get update && apt-get install -y --no-install-recommends make git libstdc++6 && rm -rf /var/lib/apt/lists/*
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm && node --version && npm --version
ENV PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1 NPM_CONFIG_UPDATE_NOTIFIER=false HOME=/tmp
WORKDIR /work
