from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Any, Dict, List, Optional


class SignalStatus(str, Enum):
    """Outcome of running a signal command at one commit.

    `PASS` and `FAIL` are exactly that: the test passed, the test failed.
    `INCONCLUSIVE` means we couldn't trust the result. Two ways it fires:
      1. The output matched a profile-declared `inconclusive_patterns` entry
         (env failures: bundler can't load gems, DB unreachable, the test
         references code that didn't exist yet at this commit, etc.).
      2. The exit code is neither in `good_exit_codes` nor `bad_exit_codes`
         (e.g. 130 SIGINT, 137 OOM kill, 139 segfault).
    """

    PASS = "PASS"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"


@dataclass
class CandidateFix:
    commit_hash: str
    parent_hash: Optional[str]
    message: str
    changed_files: List[str] = field(default_factory=list)
    source: str = "commit_message"


@dataclass
class SignalResult:
    status: SignalStatus
    commit_hash: str
    signal_name: str
    command: str
    exit_code: Optional[int]
    stdout: str = ""
    stderr: str = ""
    duration_seconds: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        return data


@dataclass
class RegressionResult:
    fixing_commit: str
    inducing_commit: Optional[str]
    working_commit: Optional[str]
    signal_name: str
    status: str
    evidence: Dict[str, Any] = field(default_factory=dict)
    # First-parent of fixing_commit (sandwich / localization parent, from git).
    fix_parent_commit: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
