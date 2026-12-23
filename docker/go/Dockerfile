# factory sandbox image: Go toolchain + golangci-lint. Runs as the worktree owner with a read-only root fs:
# caches live in the named volumes factory-gomod / factory-gocache (mode 1777 so any uid can write).
ARG GO_IMAGE=golang:1.23-alpine
FROM ${GO_IMAGE}
ARG GOLANGCI_LINT_VERSION=v1.61.0
RUN apk add --no-cache git make \
 && wget -qO- "https://raw.githubusercontent.com/golangci/golangci-lint/${GOLANGCI_LINT_VERSION}/install.sh" \
    | sh -s -- -b /usr/local/bin "${GOLANGCI_LINT_VERSION}" \
 && mkdir -p /cache/gomod /cache/gocache /work && chmod 1777 /cache/gomod /cache/gocache
ENV GOMODCACHE=/cache/gomod GOCACHE=/cache/gocache GOLANGCI_LINT_CACHE=/tmp/golangci \
    GOFLAGS=-buildvcs=false GOTOOLCHAIN=local CGO_ENABLED=0 HOME=/tmp
WORKDIR /work
