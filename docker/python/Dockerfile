# factory sandbox image: Python + ruff, mypy, pytest, uv (for uv.lock). Pip cache in the named volume factory-pip.
ARG PY_IMAGE=python:3.12-slim
FROM ${PY_IMAGE}
RUN pip install --no-cache-dir ruff mypy pytest uv \
 && apt-get update && apt-get install -y --no-install-recommends make git && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /cache/pip /work && chmod 1777 /cache/pip
ENV PIP_CACHE_DIR=/cache/pip PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1 HOME=/tmp
WORKDIR /work
