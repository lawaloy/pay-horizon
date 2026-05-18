# shellcheck shell=bash
# Sourced inside the runtime container before project commands (`docker exec … bash -lc`).
# Prepends PATH with /opt/ruby/<version>/bin when /workspace/.ruby-version matches an
# opt-in Rubies baked into the image (see install_extra_rubies.sh).

_payhorizon_workdir="${PAYHORIZON_WORKSPACE:-/workspace}"

if [[ ! -d "${_payhorizon_workdir}" ]]; then
  return 0 2>/dev/null || exit 0
fi

_vf="${_payhorizon_workdir}/.ruby-version"
if [[ ! -f "${_vf}" ]]; then
  return 0 2>/dev/null || exit 0
fi

_raw="$(tr -d '\r\n' < "${_vf}" | head -c 64)"
_v="${_raw#ruby-}"
_v="${_v// /}"

if [[ -z "${_v}" ]]; then
  return 0 2>/dev/null || exit 0
fi

if [[ -d "/opt/ruby/${_v}/bin" ]]; then
  export PATH="/opt/ruby/${_v}/bin:${PATH}"
  return 0 2>/dev/null || exit 0
fi

echo "payhorizon multi_ruby: .ruby-version requests '${_v}' but /opt/ruby/${_v} is missing; using image default Ruby (rebuild with RUBY_EXTRA_VERSIONS or fix known_versions)." >&2
return 0 2>/dev/null || exit 0
