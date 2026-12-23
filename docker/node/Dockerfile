# factory sandbox image: Node + typescript, eslint. npm cache in the named volume factory-npm.
ARG NODE_IMAGE=node:22-slim
FROM ${NODE_IMAGE}
RUN npm install -g --no-fund --no-audit typescript eslint \
 && apt-get update && apt-get install -y --no-install-recommends git make && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /cache/npm /work && chmod 1777 /cache/npm
ENV NPM_CONFIG_CACHE=/cache/npm NPM_CONFIG_UPDATE_NOTIFIER=false HOME=/tmp
WORKDIR /work
