#!/bin/bash
# Build additional Ruby interpreters under /opt/ruby/<ver> for bisect scans where
# .ruby-version drifts across history. Comma-separated list, e.g. "3.3.7,3.4.1".
#
# Intended to run once at image build time (see Dockerfile). No-op when $1 empty.

set -euo pipefail

list_raw="${1:-}"
list_trimmed="${list_raw// /}"

if [[ -z "${list_trimmed}" ]]; then
  exit 0
fi

export DEBIAN_FRONTEND=noninteractive

apt-get update
apt-get install -y --no-install-recommends \
  autoconf \
  ca-certificates \
  bison \
  libbz2-dev \
  libgdbm-compat-dev \
  libgdbm-dev \
  liblzma-dev \
  libncurses-dev \
  libreadline-dev \
  libsqlite3-dev \
  libffi-dev \
  libssl-dev \
  libyaml-dev \
  patch \
  pkg-config \
  zlib1g-dev \
  xz-utils \
  wget

tmpdir="$(mktemp -d)"
trap 'rm -rf "${tmpdir}"' EXIT

git clone --depth 1 https://github.com/rbenv/ruby-build.git "${tmpdir}/ruby-build"
pushd "${tmpdir}/ruby-build" >/dev/null
PREFIX=/usr/local ./install.sh
popd >/dev/null

IFS=',' read -r -a versions <<<"${list_trimmed}"
for raw in "${versions[@]}"; do
  ver="${raw// /}"
  if [[ -z "${ver}" ]]; then
    continue
  fi
  target="/opt/ruby/${ver}"
  if [[ -d "${target}/bin" ]]; then
    continue
  fi
  echo "ruby-build installing ${ver} -> ${target}"
  mkdir -p /opt/ruby
  # Keep images smaller; Mastodon bundles already ship full gem sources.
  RUBY_CONFIGURE_OPTS="--disable-install-doc" ruby-build "${ver}" "${target}"
  "${target}/bin/gem" install bundler -v '2.5.6' --no-document
done

rm -rf /var/lib/apt/lists/*
