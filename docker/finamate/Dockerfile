# factory sandbox image for the Finamate monorepo: Go + golangci-lint, Python + uv and ruff, Node.
# golangci-lint is compiled here: a release built with an older Go refuses modules that need a newer one.
# v1, as the repo's `.golangci.yml` has the v1 format.
ARG GO_IMAGE=golang:1.25-bookworm
ARG PY_IMAGE=python:3.12-slim-bookworm
ARG NODE_IMAGE=node:22-bookworm-slim
FROM ${NODE_IMAGE} AS node
FROM ${GO_IMAGE} AS go
ARG GOLANGCI_LINT_VERSION=v1.64.8
RUN CGO_ENABLED=0 GOBIN=/out go install "github.com/golangci/golangci-lint/cmd/golangci-lint@${GOLANGCI_LINT_VERSION}"
FROM ${PY_IMAGE}
RUN pip install --no-cache-dir ruff uv \
 && apt-get update && apt-get install -y --no-install-recommends make git libstdc++6 && rm -rf /var/lib/apt/lists/*
COPY --from=go /usr/local/go /usr/local/go
COPY --from=go /out/golangci-lint /usr/local/bin/golangci-lint
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm
ENV PATH=/usr/local/go/bin:$PATH GOTOOLCHAIN=local CGO_ENABLED=0 GOLANGCI_LINT_CACHE=/tmp/golangci \
    PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1 NPM_CONFIG_UPDATE_NOTIFIER=false HOME=/tmp
RUN go version && golangci-lint --version && node --version && npm --version && uv --version
WORKDIR /work
