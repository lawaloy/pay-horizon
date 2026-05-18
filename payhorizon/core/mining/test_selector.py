import shlex
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from ..base.path_glob import glob_match as _glob_match


class TestSelector:
    __test__ = False

    def __init__(self, include_patterns: Optional[Iterable[str]] = None):
        self.include_patterns = list(include_patterns) if include_patterns else [
            "spec/**/*_spec.rb",
        ]

    def select_tests(self, changed_files: List[str]) -> List[str]:
        selected: List[str] = []

        for raw_path in changed_files:
            path = Path(raw_path).as_posix()
            if any(_glob_match(path, pattern) for pattern in self.include_patterns):
                selected.append(path)

        return selected


def _quoted_join(paths: Iterable[str]) -> str:
    return " ".join(shlex.quote(p) for p in paths)


def resolve_companion_tests(
    paths: List[str],
    *,
    rules: List[Dict[str, Any]],
    files_at_fix: Iterable[str],
) -> List[str]:
    """Map source paths to their actual test files using profile rules.

    Why this exists: Vitest ``related <source>`` exits 0 with "No test files
    found" when a touched source has no statically-importing test, which makes
    a frontend candidate look like a clean pass-at-fix even when it's literally
    untested. Resolving sources to their *companion* test files up front means
    we either run a real test (signal) or drop the source (correct skip),
    instead of silently emitting a false negative.

    Each rule is a mapping with:

      - ``source_patterns``: list of fnmatch globs. Files matching any pattern
        bind to this rule. First-match-wins across the rule list.
      - ``keep_as_is`` (bool, default false): when true, matching paths pass
        through unchanged. Use for rules that catch already-test files (e.g.
        ``app/javascript/**/*.test.tsx``) that should run directly.
      - ``test_path_templates``: list of Python format strings with ``{dir}``
        and ``{stem}`` placeholders (derived from the source path). Each
        template is substituted to a literal path; templates whose path is
        present in ``files_at_fix`` contribute one companion entry.
      - ``drop_when_empty`` (bool, default true): when companion resolution
        produces no hits for a source, drop it (default) or keep the original
        source path (false; lets a downstream rule like Vitest ``related``
        still take a swing at it).

    Paths matching no rule pass through unchanged. Output preserves first-seen
    order and is de-duplicated.
    """
    if not rules:
        return list(paths)

    fix_set = set(files_at_fix) if not isinstance(files_at_fix, (set, frozenset)) else files_at_fix
    seen: set = set()
    out: List[str] = []

    def _emit(value: str) -> None:
        if value not in seen:
            seen.add(value)
            out.append(value)

    for raw_path in paths:
        path = Path(raw_path).as_posix()

        matched_rule: Optional[Dict[str, Any]] = None
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            source_patterns = rule.get("source_patterns") or []
            if not isinstance(source_patterns, list):
                continue
            if any(
                isinstance(pat, str) and _glob_match(path, pat)
                for pat in source_patterns
            ):
                matched_rule = rule
                break

        if matched_rule is None:
            _emit(path)
            continue

        if matched_rule.get("keep_as_is"):
            _emit(path)
            continue

        templates = matched_rule.get("test_path_templates") or []
        if not isinstance(templates, list):
            templates = []

        p = Path(path)
        ctx = {
            "dir": p.parent.as_posix(),
            "stem": p.stem,
            "ext": p.suffix.lstrip("."),
        }

        companions: List[str] = []
        for tmpl in templates:
            if not isinstance(tmpl, str) or not tmpl.strip():
                continue
            try:
                resolved = tmpl.format(**ctx)
            except (KeyError, IndexError):
                continue
            if resolved in fix_set:
                companions.append(resolved)

        if companions:
            for c in companions:
                _emit(c)
            continue

        drop_when_empty = matched_rule.get("drop_when_empty", True)
        if not drop_when_empty:
            _emit(path)

    return out


def build_changed_tests_signal_command(
    test_files: List[str],
    *,
    command_template: str,
    command_by_glob: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Build the shell signal for scan changed-tests runs.

    When ``command_by_glob`` is set, each YAML row is checked in order; every
    file is assigned to the first row whose ``patterns`` match (``fnmatch``).
    Rows with at least one file produce ``command.format(test_files=...)``;
    those parts are chained with `` && `` (Ruby/boot first, Vitest later in
    typical profiles). If omitted, ``command_template`` receives all paths.
    """

    if not command_by_glob:
        return command_template.format(test_files=_quoted_join(test_files))

    leftovers = list(test_files)
    segments: List[str] = []

    for row in command_by_glob:
        if not isinstance(row, dict):
            continue
        raw_pats = row.get("patterns")
        cmd_tpl = row.get("command")
        if not isinstance(cmd_tpl, str) or not cmd_tpl.strip():
            continue
        pats: List[str] = []
        if isinstance(raw_pats, str) and raw_pats.strip():
            pats.append(raw_pats.strip())
        elif isinstance(raw_pats, list):
            pats.extend(str(p).strip() for p in raw_pats if isinstance(p, str) and str(p).strip())
        if not pats:
            continue

        matched = [
            path
            for path in leftovers
            if any(_glob_match(path, pattern) for pattern in pats)
        ]
        if not matched:
            continue
        leftovers = [p for p in leftovers if p not in matched]
        segments.append(cmd_tpl.strip().format(test_files=_quoted_join(matched)))

    if leftovers:
        raise ValueError(
            "No matching command_by_glob rule for changed files; "
            f"add patterns or tighten include_patterns: {leftovers!r}"
        )

    if not segments:
        return command_template.format(test_files=_quoted_join(test_files))

    return " && ".join(segments)
