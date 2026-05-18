"""Tests for CandidateFixDetector profile-driven filters."""

from unittest.mock import MagicMock

from payhorizon.core.mining.candidate_detector import CandidateFixDetector


def test_exclude_keyword_filters_message():
    repo = MagicMock()
    repo.list_commits.return_value = ["c1"]
    repo.parent_hashes.return_value = ["p"]
    repo.commit_message.return_value = "Fix typo in README"
    repo.changed_files.return_value = ["a.rb"]
    repo.get_parent.return_value = "p"
    cfg = {"keywords": ["fix"], "exclude_keywords": ["readme"]}
    assert CandidateFixDetector.from_config(cfg).find_candidates(repo, "main", 10) == []


def test_skip_merge_commits_ignores_multi_parent():
    repo = MagicMock()
    repo.list_commits.return_value = ["merge-sha", "c1"]
    repo.parent_hashes.side_effect = lambda h: {"merge-sha": ["p1", "p2"], "c1": ["p"]}[h]
    repo.commit_message.side_effect = lambda h: {
        "merge-sha": "Merge branch x",
        "c1": "fix broken spec",
    }[h]
    repo.changed_files.side_effect = lambda h: ["spec/x_spec.rb"]
    repo.get_parent.return_value = "p"
    det = CandidateFixDetector.from_config({"skip_merge_commits": True, "keywords": ["fix"]})
    hashes = [c.commit_hash for c in det.find_candidates(repo, "main", 10)]
    assert hashes == ["c1"]


def test_include_patterns_require_matching_changed_file():
    det = CandidateFixDetector.from_config(
        {"keywords": ["fix"], "include_changed_paths": ["spec/*_spec.rb"]}
    )
    repo = MagicMock()
    repo.list_commits.return_value = ["c1"]
    repo.parent_hashes.return_value = ["p"]
    repo.commit_message.return_value = "Fix bug"
    repo.get_parent.return_value = "p"

    repo.changed_files.return_value = ["app/foo.rb"]
    assert det.find_candidates(repo, "main", 10) == []

    repo.changed_files.return_value = ["spec/foo_spec.rb"]
    candidates = det.find_candidates(repo, "main", 10)
    assert len(candidates) == 1 and candidates[0].commit_hash == "c1"


def test_exclude_patterns_drop_when_any_path_matches():
    det = CandidateFixDetector.from_config(
        {"keywords": ["fix"], "exclude_changed_paths": ["vendor/*"]}
    )
    repo = MagicMock()
    repo.list_commits.return_value = ["c1"]
    repo.parent_hashes.return_value = ["p"]
    repo.commit_message.return_value = "fix deps"
    repo.get_parent.return_value = "p"
    repo.changed_files.return_value = ["vendor/foo.rb"]
    assert det.find_candidates(repo, "main", 10) == []


def test_changed_paths_must_match_test_selector_requires_spec_overlap():
    profile = {"test_selector": {"include_patterns": ["spec/**/*_spec.rb", "spec/*_spec.rb"]}}
    det = CandidateFixDetector.from_config(
        {"keywords": ["fix"], "changed_paths_must_match_test_selector": True},
        profile=profile,
    )
    repo = MagicMock()
    repo.list_commits.return_value = ["bad", "good"]
    repo.parent_hashes.return_value = ["p"]
    repo.commit_message.return_value = "Fix bug"
    repo.get_parent.return_value = "p"
    repo.changed_files.side_effect = lambda h: {
        "bad": ["app/models/x.rb"],
        "good": ["spec/x_spec.rb"],
    }[h]
    hashes = [c.commit_hash for c in det.find_candidates(repo, "main", 10)]
    assert hashes == ["good"]


def test_require_commit_message_keyword_false():
    det = CandidateFixDetector.from_config(
        {"keywords": ["fix"], "require_commit_message_keyword": False},
    )
    repo = MagicMock()
    repo.list_commits.return_value = ["c1"]
    repo.parent_hashes.return_value = ["p"]
    repo.commit_message.return_value = "chore deps roll"
    repo.changed_files.return_value = ["readme.md"]
    repo.get_parent.return_value = "p"
    assert len(det.find_candidates(repo, "main", 10)) == 1


def test_regression_hint_sort_and_max_candidates():
    profile = {"test_selector": {"include_patterns": ["spec/**/*_spec.rb", "spec/*_spec.rb"]}}
    cfg = {
        "keywords": ["fix"],
        "changed_paths_must_match_test_selector": True,
        "candidate_sort_strategy": "regression_hint_then_rev",
        "max_candidates_after_filter": 1,
    }
    det = CandidateFixDetector.from_config(cfg, profile=profile)
    repo = MagicMock()
    repo.list_commits.return_value = ["c_new", "c_old"]
    repo.parent_hashes.return_value = ["p"]
    repo.commit_message.return_value = "Fix bug"
    repo.get_parent.return_value = "p"
    repo.changed_files.side_effect = lambda h: {
        "c_new": ["spec/a_spec.rb"],
        "c_old": ["spec/b_spec.rb", "app/widget.rb"],
    }[h]
    out = det.find_candidates(repo, "main", 10)
    assert len(out) == 1 and out[0].commit_hash == "c_old"


def test_min_max_changed_files():
    det = CandidateFixDetector.from_config(
        {"keywords": ["x"], "min_changed_files": 2, "max_changed_files": 3}
    )
    repo = MagicMock()
    repo.list_commits.return_value = ["a", "b", "c", "d"]
    repo.parent_hashes.return_value = ["p"]
    repo.commit_message.return_value = "Fix x"
    repo.get_parent.return_value = "p"

    repo.changed_files.side_effect = [
        ["1.rb"],
        ["1.rb", "2.rb"],
        ["1.rb", "2.rb", "3.rb"],
        ["1.rb", "2.rb", "3.rb", "4.rb"],
    ]
    out = det.find_candidates(repo, "main", 10)
    assert [c.commit_hash for c in out] == ["b", "c"]
