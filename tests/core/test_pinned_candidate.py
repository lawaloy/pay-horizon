import pytest

from payhorizon.core.vcs.pinned_candidate import (
    github_repo_from_profile,
    parse_github_repo_arg,
    parse_github_repo_slug,
)
from payhorizon.core.config.profile import ProfileError


def test_parse_github_https():
    assert parse_github_repo_slug("https://github.com/mastodon/mastodon.git") == (
        "mastodon",
        "mastodon",
    )


def test_parse_github_ssh():
    assert parse_github_repo_slug("git@github.com:rails/rails.git") == ("rails", "rails")


def test_parse_github_unknown():
    assert parse_github_repo_slug("https://gitlab.com/a/b") is None


def test_parse_github_repo_arg_ok():
    assert parse_github_repo_arg("foo/bar") == ("foo", "bar")


@pytest.mark.parametrize("bad", ["foo", "foo/bar/baz", ""])
def test_parse_github_repo_arg_errors(bad):
    with pytest.raises(ProfileError):
        parse_github_repo_arg(bad)


def test_github_repo_from_profile_reads_workspace_upstream():
    profile = {
        "workspace": {"upstream": "https://github.com/octocat/hello-world"},
    }
    assert github_repo_from_profile(profile) == ("octocat", "hello-world")
