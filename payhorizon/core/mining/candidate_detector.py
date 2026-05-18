from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from ..vcs.git_repository import GitRepository
from ..base.models import CandidateFix
from ..base.path_glob import glob_match
from .test_selector import TestSelector


def _norm_path(path: str) -> str:
    return path.replace("\\", "/")


class CandidateFixDetector:
    """Heuristic selection of fixing-leaning commits on a branch."""

    def __init__(
        self,
        keywords: Iterable[str],
        *,
        exclude_keywords: Optional[Iterable[str]] = None,
        skip_merge_commits: bool = False,
        include_changed_path_patterns: Optional[Sequence[str]] = None,
        exclude_changed_path_patterns: Optional[Sequence[str]] = None,
        min_changed_files: int = 0,
        max_changed_files: Optional[int] = None,
        require_commit_message_keyword: bool = True,
        max_candidates_after_filter: Optional[int] = None,
        candidate_sort_strategy: str = "rev_list",
    ):
        self.keywords = tuple(str(k).lower() for k in keywords)
        self.exclude_keywords = tuple(str(k).lower() for k in (exclude_keywords or ()))
        self.skip_merge_commits = bool(skip_merge_commits)
        self.include_patterns = tuple(str(p) for p in (include_changed_path_patterns or ()))
        self.exclude_patterns = tuple(str(p) for p in (exclude_changed_path_patterns or ()))
        self.min_changed_files = max(0, int(min_changed_files))
        self.max_changed_files = (
            None if max_changed_files is None else max(0, int(max_changed_files))
        )
        self.require_commit_message_keyword = bool(require_commit_message_keyword)
        self.max_candidates_after_filter = (
            None if max_candidates_after_filter is None
            else max(0, int(max_candidates_after_filter))
        )
        strat = str(candidate_sort_strategy or "rev_list").strip().lower()
        if strat not in ("rev_list", "regression_hint_then_rev"):
            raise ValueError(
                f"Unsupported candidate_sort_strategy: {candidate_sort_strategy!r}. "
                f"Known: 'rev_list', 'regression_hint_then_rev'."
            )
        self.candidate_sort_strategy = strat

    @classmethod
    def _resolve_include_patterns(
        cls, cfg: Dict, profile: Optional[Dict]
    ) -> Tuple[str, ...]:
        """Merge explicit path globs with test_selector globs when requested."""
        raw = cfg.get("include_changed_paths") or cfg.get("include_changed_path_patterns")
        explicit: List[str] = []
        if isinstance(raw, str) and raw.strip():
            explicit.append(raw.strip())
        elif isinstance(raw, list):
            explicit.extend(str(p).strip() for p in raw if isinstance(p, str) and p.strip())

        match_ts = bool(cfg.get("changed_paths_must_match_test_selector", False))
        if match_ts:
            ts_cfg = (profile or {}).get("test_selector") if profile else {}
            ts_cfg = ts_cfg if isinstance(ts_cfg, dict) else {}
            raw_patts = ts_cfg.get("include_patterns")
            patt_list = raw_patts if isinstance(raw_patts, list) else None
            ts = TestSelector(include_patterns=patt_list)
            merged: List[str] = list(ts.include_patterns)
            for x in explicit:
                if x not in merged:
                    merged.append(x)
            return tuple(merged)
        return tuple(explicit)

    @classmethod
    def from_config(cls, cfg: Dict, *, profile: Optional[Dict] = None) -> "CandidateFixDetector":
        include_patterns = cls._resolve_include_patterns(cfg, profile)
        mc = cfg.get("max_candidates_after_filter")
        return cls(
            keywords=cfg.get("keywords", ["fix", "bug", "regression"]),
            exclude_keywords=cfg.get("exclude_keywords"),
            skip_merge_commits=bool(cfg.get("skip_merge_commits", False)),
            include_changed_path_patterns=include_patterns,
            exclude_changed_path_patterns=cfg.get("exclude_changed_paths")
            or cfg.get("exclude_changed_path_patterns"),
            min_changed_files=int(cfg.get("min_changed_files", 0)),
            max_changed_files=cfg.get("max_changed_files"),
            require_commit_message_keyword=bool(cfg.get("require_commit_message_keyword", True)),
            max_candidates_after_filter=None if mc is None else mc,
            candidate_sort_strategy=str(cfg.get("candidate_sort_strategy", "rev_list")),
        )

    def _message_ok(self, message_lower: str) -> bool:
        if self.exclude_keywords and any(x in message_lower for x in self.exclude_keywords):
            return False
        if not self.require_commit_message_keyword:
            return True
        return any(k in message_lower for k in self.keywords)

    def _changed_files_ok(self, changed: List[str]) -> bool:
        n = len(changed)
        if n < self.min_changed_files:
            return False
        if self.max_changed_files is not None and n > self.max_changed_files:
            return False
        normed = [_norm_path(p) for p in changed]
        if self.exclude_patterns:
            for pat in self.exclude_patterns:
                if any(glob_match(p, pat) for p in normed):
                    return False
        if self.include_patterns:
            return any(
                glob_match(p, pat) for p in normed for pat in self.include_patterns
            )
        return True

    def find_candidates(self, repo: GitRepository, branch: str, max_commits: int) -> List[CandidateFix]:
        candidates: List[CandidateFix] = []
        parent_hashes_fn: Callable[[str], List[str]] = repo.parent_hashes

        for commit_hash in repo.list_commits(branch=branch, max_count=max_commits):
            if self.skip_merge_commits and len(parent_hashes_fn(commit_hash)) > 1:
                continue
            message = repo.commit_message(commit_hash)
            message_lower = message.lower()
            if not self._message_ok(message_lower):
                continue
            changed = repo.changed_files(commit_hash)
            if not self._changed_files_ok(changed):
                continue
            candidates.append(
                CandidateFix(
                    commit_hash=commit_hash,
                    parent_hash=repo.get_parent(commit_hash),
                    message=message,
                    changed_files=changed,
                )
            )

        candidates = self._apply_candidate_postprocess(candidates)
        return candidates

    def _regression_hint_rank(self, candidate: CandidateFix) -> int:
        """Higher = run first when ``regression_hint_then_rev`` sorting is enabled."""
        normed = [_norm_path(p) for p in candidate.changed_files]
        patterns = self.include_patterns
        spec_hits = 0
        for p in normed:
            must_spec = False
            if not patterns:
                must_spec = p.startswith("spec/")
            else:
                must_spec = any(glob_match(p, pat) for pat in patterns)
            if must_spec:
                spec_hits += 1

        prefixes = ("app/", "lib/", "config/")
        prodish = sum(1 for p in normed if p.startswith(prefixes))

        # Weight spec touches heavily; bounded production-ish churn as a weaker boost.
        return spec_hits * 100 + min(prodish, 40)

    def _apply_candidate_postprocess(self, candidates: List[CandidateFix]) -> List[CandidateFix]:
        if self.candidate_sort_strategy == "regression_hint_then_rev":
            enumerated = list(enumerate(candidates))
            enumerated.sort(key=lambda ic: (-self._regression_hint_rank(ic[1]), ic[0]))
            candidates = [c for _, c in enumerated]

        if self.max_candidates_after_filter is not None:
            candidates = candidates[: self.max_candidates_after_filter]
        return candidates
