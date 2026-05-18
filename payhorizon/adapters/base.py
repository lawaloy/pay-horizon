from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, List, Optional

from payhorizon.core.base.models import SignalResult


class ProjectAdapter(ABC):
    @abstractmethod
    def name(self) -> str:
        raise NotImplementedError

    @abstractmethod
    def detect(self, repo_path: Path) -> bool:
        raise NotImplementedError

    @abstractmethod
    def setup(self, repo_path: Path, profile: Dict[str, Any]) -> None:
        raise NotImplementedError

    @abstractmethod
    def evaluate(self, repo_path: Path, commit_hash: str, signal: Any, profile: Dict[str, Any]) -> SignalResult:
        raise NotImplementedError

    def recovery_prepare(self, repo_path: Path, profile: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Run optional pre-flight / repair commands before evaluating a signal at a checkout.

        Used by RegressionSearch between `git checkout` and `evaluate()`, e.g.
        ``bundle check`` then ``bundle install`` when dependencies drift on
        historical commits. Default: no-op.

        Implementations may return a small telemetry dict about what ran (e.g.
        ``recovery.steps``); callers ignore this today but it is reserved for tooling.
        """
        return None

    def builtin_inconclusive_patterns(self) -> List[str]:
        """Substrings the adapter knows mean "environmental failure, not a regression."

        Layered UNDER the profile's ``classification.inconclusive_patterns``
        (set union, case-insensitive). Default: empty list -- generic adapters
        contribute nothing and rely entirely on the profile. Project-typed
        adapters (Rails, Node, Python) override to ship a sensible baseline so
        every profile of that type doesn't have to re-list Bundler / Yarn /
        Pip-style infrastructure failures.
        """
        return []
