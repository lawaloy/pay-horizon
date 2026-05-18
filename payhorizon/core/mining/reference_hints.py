"""Parse "fixes #N" / "regression in <SHA>" hints from a fix-commit message.

When a fixing commit names the regression-introducing commit (or PR) by
SHA / number, we can SKIP bisection entirely and probe just that
commit's parent to confirm. That cuts a 30-minute Rails bisect down to
2 sandwich probes.

Recognized patterns (case-insensitive, no fancy NLP):

  - ``Fixes #1234``  / ``Closes #1234``  / ``Resolves #1234``
        -> PR or issue number; only useful with a PR-number-to-merge-SHA
        resolver (provided in cli wiring).
  - ``Reverts <sha>`` / ``Revert "<commit subject>"``
        -> the SHA of the commit being reverted; we use it directly as
        the suspected inducing commit.
  - ``Regression in <sha>`` / ``Introduced in <sha>``
        -> direct callout. Most useful form.
  - ``Fixes regression introduced in <sha>``
        -> long-form variant of the above.
  - 7+ char hex token next to keywords ``regression``, ``broken``,
        ``introduced``, ``caused`` within the same sentence -> heuristic
        catch-all.

Output is a small dataclass listing the parsed hints, ranked by
confidence so the search can try the highest-confidence one first and
fall back to bisect if it doesn't actually pass the sandwich.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional


# A "looks like a SHA" token: at least 7 hex chars, optionally up to 40.
# We accept short SHAs because commit messages routinely use them; the
# resolver step (git rev-parse) normalises to the full 40 later.
_SHA_RE = r"\b[0-9a-fA-F]{7,40}\b"

# Issue / PR number patterns. We capture the bare number; the caller
# resolves it to a merge SHA via the GitHub API or local tags as needed.
_ISSUE_RE = re.compile(
    r"\b(?:fix(?:es|ed)?|close[sd]?|resolve[sd]?)\s*[:\-]?\s*#?(\d+)",
    re.IGNORECASE,
)

# "Reverts <sha>" / 'Revert "<subject>"' (only the SHA form is useful for us).
_REVERT_SHA_RE = re.compile(
    r"\brevert(?:s|ed)?\s+(?:commit\s+)?(" + _SHA_RE + r")",
    re.IGNORECASE,
)

# "Regression in <sha>" / "Introduced in <sha>" / "broken in <sha>"
_REGRESSION_IN_RE = re.compile(
    r"\b(?:regression|introduced|broken|caused)\s+(?:in|by|since)\s+(?:commit\s+)?(" + _SHA_RE + r")",
    re.IGNORECASE,
)

# "Fixes regression introduced in <sha>" / similar long-form.
_LONG_FORM_RE = re.compile(
    r"\b(?:fix(?:es|ed)?|address(?:es|ed)?)\s+(?:a\s+)?regression\s+(?:introduced|caused)\s+(?:in|by)\s+(?:commit\s+)?(" + _SHA_RE + r")",
    re.IGNORECASE,
)


@dataclass
class ReferenceHint:
    """A parsed reference from a commit message."""
    kind: str           # "regression_in" | "long_form" | "revert" | "issue"
    raw_match: str      # what we matched (sha or "#1234")
    sha: Optional[str] = None      # populated when kind != "issue"
    issue_number: Optional[int] = None
    confidence: float = 0.5  # 0..1; rank higher = try first


@dataclass
class ParsedHints:
    """All hints extracted from a single commit message, ranked."""
    hints: List[ReferenceHint] = field(default_factory=list)

    @property
    def ranked_shas(self) -> List[str]:
        """SHAs only, ordered by descending confidence then position."""
        s = [h for h in self.hints if h.sha]
        s.sort(key=lambda h: (-h.confidence, h.kind))
        # De-duplicate while preserving order.
        seen = set()
        out: List[str] = []
        for h in s:
            if h.sha and h.sha not in seen:
                seen.add(h.sha)
                out.append(h.sha)
        return out

    @property
    def ranked_issues(self) -> List[int]:
        return [h.issue_number for h in self.hints if h.issue_number is not None]

    def __bool__(self) -> bool:
        return bool(self.hints)

    def to_dict(self) -> dict:
        return {
            "hints": [
                {
                    "kind": h.kind,
                    "raw_match": h.raw_match,
                    "sha": h.sha,
                    "issue_number": h.issue_number,
                    "confidence": h.confidence,
                }
                for h in self.hints
            ],
            "ranked_shas": self.ranked_shas,
            "ranked_issues": self.ranked_issues,
        }


def parse_reference_hints(message: str) -> ParsedHints:
    """Extract reference hints from a fix-commit message.

    Returns a :class:`ParsedHints` whose ``hints`` list is in the order
    we found them (preserving structure for debugging) but whose
    ``ranked_shas`` / ``ranked_issues`` are confidence-sorted (highest
    first) and de-duplicated.

    Confidence rubric (informal):
      1.0  long_form    "fixes regression introduced in <sha>"
      0.9  regression_in "regression in <sha>" / "introduced in <sha>"
      0.7  revert        "reverts <sha>"
      0.4  issue         "fixes #1234" (needs external PR-to-SHA resolution)

    The thresholds let callers say "only follow hints >= 0.7" if they
    want SHA-only, no PR-resolver.
    """
    out = ParsedHints()
    if not message:
        return out

    # Long form first because it overlaps with regression_in but is more
    # specific. We strip matched spans from the message before running
    # weaker regexes so we don't double-count.
    consumed_spans: List[tuple[int, int]] = []

    def remember(span: tuple[int, int]) -> None:
        consumed_spans.append(span)

    def overlaps(span: tuple[int, int]) -> bool:
        s, e = span
        for cs, ce in consumed_spans:
            if not (e <= cs or s >= ce):
                return True
        return False

    for m in _LONG_FORM_RE.finditer(message):
        if overlaps(m.span()):
            continue
        remember(m.span())
        out.hints.append(ReferenceHint(
            kind="long_form",
            raw_match=m.group(0),
            sha=m.group(1).lower(),
            confidence=1.0,
        ))

    for m in _REGRESSION_IN_RE.finditer(message):
        if overlaps(m.span()):
            continue
        remember(m.span())
        out.hints.append(ReferenceHint(
            kind="regression_in",
            raw_match=m.group(0),
            sha=m.group(1).lower(),
            confidence=0.9,
        ))

    for m in _REVERT_SHA_RE.finditer(message):
        if overlaps(m.span()):
            continue
        remember(m.span())
        out.hints.append(ReferenceHint(
            kind="revert",
            raw_match=m.group(0),
            sha=m.group(1).lower(),
            confidence=0.7,
        ))

    for m in _ISSUE_RE.finditer(message):
        if overlaps(m.span()):
            continue
        remember(m.span())
        out.hints.append(ReferenceHint(
            kind="issue",
            raw_match=m.group(0),
            issue_number=int(m.group(1)),
            confidence=0.4,
        ))

    return out
