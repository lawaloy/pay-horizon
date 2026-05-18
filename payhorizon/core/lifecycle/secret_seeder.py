"""Auto-generate and persist test-only secrets into a profile's ``.env``.

Why this exists
---------------
``runtimes/rails/docker-compose.yml`` requires ``SECRET_KEY_BASE`` and
``OTP_SECRET`` for Mastodon-style Rails apps (their initializers refuse to
boot without them, even in ``RAILS_ENV=test``). Two failure modes we want to
avoid:

  1. **Hardcoded fallbacks in the compose template.** Those would silently
     leak the same "secret" string into every project that copies the runtime
     -- including non-test reuses. We deliberately use ``${X:?...}`` instead.

  2. **Manual operator step before first ``up``.** "Open ``.env``, run
     ``openssl rand -hex 64`` twice, paste the values" is a forgettable
     onboarding chore that only fails after compose error -- no fast feedback.

Solution: on every ``payhorizon up``, scan the profile's ``.env`` and -- only
for keys explicitly listed in ``profile.runtime.auto_generate_secrets`` that
are missing or set to a placeholder -- generate fresh random values and write
them in place. Idempotent: subsequent ``up`` calls see real values and leave
them alone.

Placeholder detection covers:

  - empty values (``KEY=``)
  - ``REPLACE_ME...`` (the convention shipped in ``.env.example``)
  - legacy ``payhorizon_test_*`` strings (the old hardcoded fallback that
    used to live in compose; treated as placeholder so a stale ``.env`` from
    before the auto-seeder existed is upgraded transparently on next ``up``).
    Cheap to keep; eliminates the silent-state risk where a teammate or CI
    machine pulls the new code with an old ``.env`` still on disk.

The file is rewritten in place, preserving comments and the ordering of
unaffected lines. Keys not present at all are appended at the end under a
clear "auto-generated" comment.
"""

from __future__ import annotations

import secrets
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


_PLACEHOLDER_PREFIXES: Tuple[str, ...] = (
    "REPLACE_ME",
    "payhorizon_test_",
)


def _is_placeholder(value: str) -> bool:
    """True when a parsed env value should be treated as 'needs generation'.

    Strips quotes (``KEY="..."``) before comparison so quoted placeholders are
    detected correctly.
    """
    v = value.strip()
    if v and v[0] in ("'", '"') and len(v) >= 2 and v[-1] == v[0]:
        v = v[1:-1]
    if not v:
        return True
    return any(v.startswith(prefix) for prefix in _PLACEHOLDER_PREFIXES)


def _normalize_specs(specs: Any) -> Dict[str, int]:
    """Coerce ``runtime.auto_generate_secrets`` YAML into ``{name: bytes}``.

    Each spec must be a mapping with ``name`` (str). ``bytes`` defaults to 32
    (yields a 64-char hex string -- enough entropy for any test-only secret).
    Invalid entries are silently skipped to keep the lifecycle resilient
    against hand-edited profiles.
    """
    out: Dict[str, int] = {}
    if not isinstance(specs, list):
        return out
    for spec in specs:
        if not isinstance(spec, dict):
            continue
        name = spec.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        raw_bytes = spec.get("bytes", 32)
        try:
            nb = max(1, int(raw_bytes))
        except (TypeError, ValueError):
            nb = 32
        out[name.strip()] = nb
    return out


def seed_secrets_in_env_file(
    env_path: Path,
    specs: Any,
) -> Dict[str, str]:
    """Ensure every spec key has a real value in ``env_path``.

    Returns ``{name: 'generated' | 'kept'}`` describing what was done. Always
    writes a non-empty result map; an empty map means nothing was configured
    or the env file is missing (the lifecycle caller treats both as no-op).

    The written file always ends with a single trailing newline, matching the
    convention of the shipped ``.env.example``.
    """
    name_to_bytes = _normalize_specs(specs)
    if not name_to_bytes or not env_path.exists():
        return {}

    original_text = env_path.read_text(encoding="utf-8")
    lines = original_text.splitlines()

    actions: Dict[str, str] = {}
    seen: set = set()
    rewritten: List[str] = []

    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or "=" not in raw:
            rewritten.append(raw)
            continue
        key, _, value = raw.partition("=")
        key = key.strip()
        if key not in name_to_bytes:
            rewritten.append(raw)
            continue
        seen.add(key)
        if _is_placeholder(value):
            generated = secrets.token_hex(name_to_bytes[key])
            rewritten.append(f"{key}={generated}")
            actions[key] = "generated"
        else:
            rewritten.append(raw)
            actions[key] = "kept"

    appended: List[str] = []
    for key, nbytes in name_to_bytes.items():
        if key in seen:
            continue
        appended.append(f"{key}={secrets.token_hex(nbytes)}")
        actions[key] = "generated"

    if appended:
        if rewritten and rewritten[-1].strip():
            rewritten.append("")
        rewritten.append("# Auto-generated by `payhorizon up` (secret_seeder)")
        rewritten.extend(appended)

    new_text = "\n".join(rewritten)
    if not new_text.endswith("\n"):
        new_text += "\n"

    if new_text != original_text:
        env_path.write_text(new_text, encoding="utf-8")

    return actions


def summarize_seed_actions(actions: Optional[Dict[str, str]]) -> Optional[str]:
    """One-line summary suitable for printing during ``up``; ``None`` if no-op."""
    if not actions:
        return None
    generated = sorted(k for k, v in actions.items() if v == "generated")
    if not generated:
        return None
    return (
        f"Auto-generated test secrets: {', '.join(generated)} "
        f"(written to the profile's .env; idempotent on subsequent `up`)."
    )
