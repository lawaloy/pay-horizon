import pytest

from payhorizon.core.mining.test_selector import (
    TestSelector,
    build_changed_tests_signal_command,
    resolve_companion_tests,
)


def test_selects_changed_spec_files():
    selector = TestSelector()
    changed_files = [
        "spec/models/user_spec.rb",
        "spec/services/user/service_spec.rb",
        "app/models/user.rb",
        "README.md",
        "spec/fixtures/user.yml",
        "test/models/user_test.rb",
    ]

    assert selector.select_tests(changed_files) == [
        "spec/models/user_spec.rb",
        "spec/services/user/service_spec.rb",
    ]


def test_selects_frontend_paths_when_patterns_include_them():
    selector = TestSelector(
        include_patterns=[
            "spec/**/*_spec.rb",
            "spec/*_spec.rb",
            "app/javascript/**/*.js",
            "app/javascript/**/*.ts",
            "app/javascript/**/*.tsx",
        ],
    )
    changed_files = [
        "app/javascript/mastodon/actions/compose.js",
        "app/javascript/mastodon/features/emoji/picker.ts",
        "app/models/user.rb",
        "spec/controllers/accounts_spec.rb",
    ]
    out = selector.select_tests(changed_files)
    assert sorted(out) == sorted(
        [
            "app/javascript/mastodon/actions/compose.js",
            "app/javascript/mastodon/features/emoji/picker.ts",
            "spec/controllers/accounts_spec.rb",
        ]
    )


def test_build_changed_tests_signal_command_default_template():
    cmd = build_changed_tests_signal_command(
        ["spec/models/a_spec.rb"],
        command_template="bundle exec rspec {test_files}",
        command_by_glob=None,
    )
    assert cmd == "bundle exec rspec spec/models/a_spec.rb"


def test_build_changed_tests_signal_command_buckets_and_chains():
    cmd = build_changed_tests_signal_command(
        ["spec/root_spec.rb", "app/javascript/mastodon/x.tsx"],
        command_template="fallback {test_files}",
        command_by_glob=[
            {"patterns": ["spec/**/*_spec.rb", "spec/*_spec.rb"], "command": "rspec {test_files}"},
            {"patterns": ["app/javascript/**/*.tsx"], "command": "yarn test:js related --run {test_files}"},
        ],
    )
    assert "rspec" in cmd and "yarn test:js related --run" in cmd
    assert "spec/root_spec.rb" in cmd and "app/javascript/mastodon/x.tsx" in cmd
    assert " && " in cmd


def test_build_changed_tests_signal_command_unmatched_raises():
    with pytest.raises(ValueError, match="No matching"):
        build_changed_tests_signal_command(
            ["lib/mystery.rb"],
            command_template="noop {test_files}",
            command_by_glob=[
                {"patterns": ["spec/**/*.rb"], "command": "rspec {test_files}"},
            ],
        )


# ---------------------------------------------------------------------------
# resolve_companion_tests
# ---------------------------------------------------------------------------


def _mastodon_js_rules():
    return [
        {
            "source_patterns": [
                "app/javascript/**/__tests__/**/*-test.tsx",
                "app/javascript/**/__tests__/**/*.test.tsx",
                "app/javascript/**/*.test.tsx",
                "app/javascript/**/*.spec.tsx",
            ],
            "keep_as_is": True,
        },
        {
            "source_patterns": [
                "app/javascript/**/*.tsx",
                "app/javascript/**/*.ts",
            ],
            "test_path_templates": [
                "{dir}/__tests__/{stem}.test.tsx",
                "{dir}/__tests__/{stem}-test.tsx",
                "{dir}/{stem}.test.ts",
            ],
            "drop_when_empty": True,
        },
    ]


def test_resolve_companion_tests_substitutes_existing_companion():
    rules = _mastodon_js_rules()
    files_at_fix = [
        "app/javascript/mastodon/components/foo.tsx",
        "app/javascript/mastodon/components/__tests__/foo.test.tsx",
        "README.md",
    ]
    out = resolve_companion_tests(
        ["app/javascript/mastodon/components/foo.tsx"],
        rules=rules,
        files_at_fix=files_at_fix,
    )
    assert out == ["app/javascript/mastodon/components/__tests__/foo.test.tsx"]


def test_resolve_companion_tests_drops_uncovered_source_by_default():
    rules = _mastodon_js_rules()
    files_at_fix = ["app/javascript/mastodon/components/foo.tsx"]  # no test
    out = resolve_companion_tests(
        ["app/javascript/mastodon/components/foo.tsx"],
        rules=rules,
        files_at_fix=files_at_fix,
    )
    assert out == []


def test_resolve_companion_tests_keep_as_is_for_test_files():
    rules = _mastodon_js_rules()
    files_at_fix = [
        "app/javascript/mastodon/components/__tests__/avatar-test.tsx",
    ]
    out = resolve_companion_tests(
        ["app/javascript/mastodon/components/__tests__/avatar-test.tsx"],
        rules=rules,
        files_at_fix=files_at_fix,
    )
    assert out == ["app/javascript/mastodon/components/__tests__/avatar-test.tsx"]


def test_resolve_companion_tests_drop_when_empty_false_keeps_source():
    rules = [
        {
            "source_patterns": ["app/javascript/**/*.tsx"],
            "test_path_templates": ["{dir}/__tests__/{stem}.test.tsx"],
            "drop_when_empty": False,
        }
    ]
    out = resolve_companion_tests(
        ["app/javascript/mastodon/components/foo.tsx"],
        rules=rules,
        files_at_fix=[],
    )
    assert out == ["app/javascript/mastodon/components/foo.tsx"]


def test_resolve_companion_tests_unmatched_path_passes_through():
    rules = _mastodon_js_rules()
    out = resolve_companion_tests(
        ["spec/models/user_spec.rb"],
        rules=rules,
        files_at_fix=[],
    )
    assert out == ["spec/models/user_spec.rb"]


def test_resolve_companion_tests_dedupes_when_two_sources_share_companion():
    rules = [
        {
            "source_patterns": ["app/javascript/**/*.tsx"],
            "test_path_templates": ["{dir}/__tests__/{stem}.test.tsx"],
        }
    ]
    files_at_fix = [
        "app/javascript/foo.tsx",
        "app/javascript/__tests__/foo.test.tsx",
    ]
    out = resolve_companion_tests(
        [
            "app/javascript/foo.tsx",
            "app/javascript/foo.tsx",
        ],
        rules=rules,
        files_at_fix=files_at_fix,
    )
    assert out == ["app/javascript/__tests__/foo.test.tsx"]


def test_resolve_companion_tests_no_rules_returns_input_copy():
    paths = ["a.rb", "b.rb"]
    out = resolve_companion_tests(paths, rules=[], files_at_fix=["a.rb"])
    assert out == paths
    assert out is not paths  # copy


def test_resolve_companion_tests_emits_multiple_companions_when_present():
    rules = [
        {
            "source_patterns": ["app/javascript/**/*.tsx"],
            "test_path_templates": [
                "{dir}/__tests__/{stem}.test.tsx",
                "{dir}/{stem}.spec.tsx",
            ],
        }
    ]
    files_at_fix = [
        "app/javascript/foo.tsx",
        "app/javascript/__tests__/foo.test.tsx",
        "app/javascript/foo.spec.tsx",
    ]
    out = resolve_companion_tests(
        ["app/javascript/foo.tsx"],
        rules=rules,
        files_at_fix=files_at_fix,
    )
    assert out == [
        "app/javascript/__tests__/foo.test.tsx",
        "app/javascript/foo.spec.tsx",
    ]
