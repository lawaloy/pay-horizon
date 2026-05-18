from payhorizon.adapters.rails.ruby_tooling import (
    needs_ruby_S_prefix,
    normalize_bundle_command,
)


def test_needs_ruby_S_prefix_windows():
    assert needs_ruby_S_prefix("Windows") is True
    assert needs_ruby_S_prefix("windows") is True
    assert needs_ruby_S_prefix("WIN32") is True


def test_needs_ruby_S_prefix_non_windows():
    assert needs_ruby_S_prefix("Linux") is False
    assert needs_ruby_S_prefix("Darwin") is False
    assert needs_ruby_S_prefix("") is False


def test_normalize_bundle_command_rewrites_on_windows():
    out = normalize_bundle_command("bundle exec rspec spec/foo_spec.rb", "Windows")
    assert out == "ruby -S bundle exec rspec spec/foo_spec.rb"


def test_normalize_bundle_command_passes_through_on_linux():
    cmd = "bundle exec rspec spec/foo_spec.rb"
    assert normalize_bundle_command(cmd, "Linux") == cmd


def test_normalize_bundle_command_passes_through_non_bundle_command():
    assert normalize_bundle_command("rspec spec/foo_spec.rb", "Windows") == "rspec spec/foo_spec.rb"
    assert normalize_bundle_command("git status", "Windows") == "git status"


def test_normalize_bundle_command_strips_for_match_only():
    """Leading whitespace shouldn't disqualify a bundle command, but the
    returned command starts at the matched position to keep callers' logs sane."""
    out = normalize_bundle_command("  bundle install  ", "Windows")
    assert out == "ruby -S bundle install"
