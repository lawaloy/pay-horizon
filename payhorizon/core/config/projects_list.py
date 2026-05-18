"""Parse project list (one profile path per line)."""

from pathlib import Path
from typing import List


def parse_projects_list(text: str, base_dir: Path) -> List[str]:
    """Return absolute profile paths from list file contents.

    - Empty lines and lines starting with ``#`` (after strip) are ignored.
    - Relative entries resolve against ``base_dir`` (typically the list file's parent).
    """
    out: List[str] = []
    base = base_dir.resolve()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        p = Path(line)
        if not p.is_absolute():
            p = (base / p).resolve()
        out.append(str(p))
    return out


def load_projects_list(list_path: Path) -> List[str]:
    resolved = list_path.expanduser().resolve()
    text = resolved.read_text(encoding="utf-8")
    return parse_projects_list(text, resolved.parent)
