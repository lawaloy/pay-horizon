"""Path glob matcher with proper ``**`` recursion semantics.

Stdlib ``fnmatch`` translates ``**`` to ``.*.*`` -- i.e. the same as ``*`` --
and treats ``**/`` as 'one or more path components'. That forces every YAML
that wants 'zero or more components' to list both ``foo/**/bar`` and
``foo/bar``, and silently misclassifies direct-child paths under deep globs
(``app/javascript/**/*.tsx`` would not match ``app/javascript/x.tsx``).

This module exposes a single helper, :func:`glob_match`, that:

  - Treats ``**/`` as zero-or-more path components (matches both ``a/b`` and
    ``a/x/y/b`` with pattern ``a/**/b``).
  - Treats ``*`` as standard glob (any run of non-slash chars).
  - Treats ``?`` as a single non-slash char.
  - Compiles each pattern once (``lru_cache``) so hot loops over candidate
    files don't pay the regex translation cost repeatedly.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import List


@lru_cache(maxsize=512)
def _compile_glob(pattern: str) -> re.Pattern[str]:
    out: List[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        if pattern.startswith("**/", i):
            out.append(r"(?:[^/]+/)*")
            i += 3
        elif pattern.startswith("**", i):
            out.append(r".*")
            i += 2
        elif pattern[i] == "*":
            out.append(r"[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append(r"[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def glob_match(path: str, pattern: str) -> bool:
    """True if ``path`` matches ``pattern`` under recursive-``**`` semantics."""
    return _compile_glob(pattern).match(path) is not None
