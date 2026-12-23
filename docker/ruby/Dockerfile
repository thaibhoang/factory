# factory sandbox image: Ruby + bundler + rubocop. Gems in the named volume factory-bundle.
ARG RUBY_IMAGE=ruby:3.3-slim
FROM ${RUBY_IMAGE}
RUN apt-get update && apt-get install -y --no-install-recommends build-essential git make libyaml-dev \
 && rm -rf /var/lib/apt/lists/* \
 && gem install --no-document rubocop \
 && mkdir -p /cache/bundle /work && chmod 1777 /cache/bundle
ENV BUNDLE_PATH=/cache/bundle BUNDLE_APP_CONFIG=/tmp/bundle HOME=/tmp
WORKDIR /work
