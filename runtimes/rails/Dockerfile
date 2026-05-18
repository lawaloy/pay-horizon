# Generic Rails runtime image for Payhorizon.
#
# Image purpose:
#   - Provide a Ruby + system-deps environment that can run a Rails project's
#     RSpec / minitest suites reliably, regardless of host OS.
#   - Be a long-running container (`sleep infinity`) so the orchestrator
#     `docker exec`s into it once per command instead of paying container
#     startup cost on every git / probe / test invocation.
#
# Parameterization:
#   - RUBY_VERSION is supplied as a build arg by docker-compose.yml, which
#     reads it from the per-project profile env file
#     (see profiles/<project>/<signal>.env.example).
#
# Project-specific things deliberately NOT baked into this image:
#   - Project source code: bind-mounted from the host at /workspace.
#   - Postgres / Redis: separate compose services on the same network.
#   - Heavy per-project tooling beyond Ruby + Postgres (e.g. extra native libs):
#     extend this Dockerfile or compose when needed.
#   - Image includes Node.js + Corepack-backed Yarn so profiles can run Vitest/
#     frontend regressions alongside RSpec/minitest; full ``node_modules`` still
#     comes from ``yarn install`` in the workspace (recovery / CI).
#   - Project-specific apt packages: this list covers the common Rails-on-
#     Postgres surface (libpq, libxml2/libxslt, libyaml, libffi, libssl) plus
#     a few media libs (libvips42, ffmpeg) that are common in Rails apps.
#     If a target project needs more, extend this Dockerfile in a per-project
#     overlay rather than dumping everything here.

ARG RUBY_VERSION=3.3.0
FROM ruby:${RUBY_VERSION}-slim

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    BUNDLE_PATH=/workspace/vendor/bundle \
    BUNDLE_JOBS=4 \
    BUNDLE_RETRY=3

# System packages: covers the gems that compile native extensions and the
# CLI tools the doctor probes shell out to (psql, redis-cli, git).
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
        build-essential \
        ca-certificates \
        curl \
        ffmpeg \
        file \
        git \
        libffi-dev \
        libicu-dev \
        libidn-dev \
        libpq-dev \
        libssl-dev \
        libvips42 \
        libxml2-dev \
        libxslt1-dev \
        libyaml-dev \
        pkg-config \
        postgresql-client \
        redis-tools \
        zlib1g-dev \
 && rm -rf /var/lib/apt/lists/*

# Optional extra Rubies under /opt/ruby/<ver>/bin — see docker-compose.yml
# ``RUBY_EXTRA_VERSIONS`` and ``profiles/*/…env``. Used when the profile enables
# ``runtime.multi_ruby.enabled`` so a single scan can ``bundle exec`` against
# the Ruby named in each checked-out ``.ruby-version``.
ARG RUBY_EXTRA_VERSIONS=
# Normalize CRLF -> LF for shell sources. Root cause when this is needed: the
# files were checked out or edited on Windows with CRLF line endings; bash
# then sees stray '\r' (e.g. ``$'\r': command not found`` on ``ruby-path.sh``).
# Prefer ``.gitattributes`` ``eol=lf`` for ``*.sh`` so the repo stores LF.
COPY install_extra_rubies.sh /tmp/install_extra_rubies.sh
RUN sed -i 's/\r$//' /tmp/install_extra_rubies.sh \
    && chmod +x /tmp/install_extra_rubies.sh \
    && bash /tmp/install_extra_rubies.sh "${RUBY_EXTRA_VERSIONS}"

RUN mkdir -p /usr/local/lib/payhorizon
COPY ruby-path.sh /usr/local/lib/payhorizon/ruby-path.sh
RUN sed -i 's/\r$//' /usr/local/lib/payhorizon/ruby-path.sh

# Bundler is shipped with Ruby >= 2.6; pin a known-good version so the
# image is reproducible across rebuilds.
RUN gem install bundler -v '2.5.6' --no-document

# Spring preloader (Payhorizon optimization #2):
# Mastodon (and many modern Rails apps) explicitly removed Spring from their
# Gemfile. We install it OUTSIDE the project bundle into Ruby's default
# GEM_HOME so it's loadable via `require 'spring/client'` BEFORE Bundler.setup
# runs (Spring's CLI then wraps Bundler itself when forking a child to actually
# run the spec). spring-commands-rspec teaches Spring how to dispatch `rspec`.
#
# What this buys: the first `spring rspec` boots Rails once (~60-90s on
# Mastodon). Every subsequent `spring rspec` forks the warm parent, paying only
# the spec-run cost (~2-15s vs ~90s). For a multi-probe localization across one
# candidate, that's ~3-10x faster end-to-end.
#
# SPRING_TMP_PATH pins the server PID + socket inside the workspace so docker-
# compose can mount it as a named volume that survives `down && up`.
ENV SPRING_TMP_PATH=/workspace/tmp/spring \
    PATH="/usr/local/bundle/bin:${PATH}"
RUN gem install spring -v '4.3.0' --no-document \
 && gem install spring-commands-rspec -v '1.0.4' --no-document
# Wrapper: the standard `gem install` binstub at /usr/local/bundle/bin/spring
# calls `Gem.use_gemdeps`, which auto-detects Mastodon's Gemfile in /workspace
# and restricts the gem path to Mastodon's bundle -- which doesn't include
# Spring (Mastodon explicitly removed Spring years ago). The wrapper unsets
# BUNDLE_GEMFILE / RUBYGEMS_GEMDEPS so the Spring CLI loads from the global
# gem dir; Spring itself then re-establishes Mastodon's bundle when forking
# the server child. This keeps Spring's preload working without modifying
# any project-side files.
RUN printf '%s\n' \
    '#!/bin/sh' \
    'unset BUNDLE_GEMFILE RUBYGEMS_GEMDEPS' \
    'exec /usr/local/bundle/bin/spring "$@"' \
    > /usr/local/bin/spring \
 && chmod +x /usr/local/bin/spring
# Spring's CLI does NOT auto-load command plugins from gems; you have to
# `require` them from `~/.spring.rb` (or `config/spring.rb` inside the
# project, which we deliberately don't touch). Without this file, `spring
# rspec ...` raises Spring::CommandNotFound deep in the client, which the
# exception handler tries to recover from by re-execing the binstub --
# producing a misleading "can't find gem spring" trace. Registering the
# rspec command up front avoids that whole detour.
RUN printf "require 'spring/commands/rspec'\n" > /root/.spring.rb

# Node.js LTS (Vitest/Yarn scripts in mixed Ruby+JS workspaces such as Mastodon).
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
 && apt-get install -y nodejs \
 && rm -rf /var/lib/apt/lists/*

RUN corepack enable

WORKDIR /workspace

# Long-running so the orchestrator can `docker exec` into us. The actual
# work happens via exec, not as the container's main process.
CMD ["sleep", "infinity"]
