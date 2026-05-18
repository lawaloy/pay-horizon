# Profiles & YAML

How **probes** work and copy-paste **profile** examples. For path and runner
semantics, see **[ARCHITECTURE.md](ARCHITECTURE.md)**.

## Probes (pre-flight)

Profiles can declare cheap probes that verify the runtime is usable _before_ a
scan starts. `doctor` runs them, and `scan` runs them as a pre-flight gate (use
`--skip-doctor` to bypass).

```yaml
probes:
  - name: ruby_present
    command: "ruby -v"
    required: true

  - name: rspec_gem_installed
    command: "test -d vendor/bundle/ruby || test -d .bundle/vendor/ruby"
    required: true
    description: "Run `bundle install` if this fails."

  - name: postgres_reachable
    command:
      "psql -h localhost -U db_user -d myapp_test -c 'select 1' >/dev/null 2>&1"
    required: false # optional probes only warn
```

Required probes block the scan; optional probes only emit warnings. Keep probes
_cheap_: a probe that takes minutes to run defeats the purpose.

## Creating a profile

### Minimal example

```yaml
project:
  name: my_project
  type: command
  repo_path: ../my_project
  branch: main

runtime:
  type: local

probes:
  - name: pytest_present
    command: "pytest --version"
    required: true

signals:
  - name: test_signal
    command: "pytest tests/"

classification:
  good_exit_codes: [0]
  bad_exit_codes: [1]
```

### Full example (Rails-shaped, local runtime)

```yaml
workspace:
  repos_root: ${PAYHORIZON_REPOS:-../meta_projects}
  upstream: https://github.com/your-org/your-rails-app.git

project:
  name: example_rails_app
  type: rails
  branch: main

runtime:
  type: local

env:
  RAILS_ENV: test

probes:
  - name: ruby_present
    command: "ruby -v"
    required: true
  - name: rspec_gem_installed
    command: "test -d vendor/bundle/ruby"
    required: true
  - name: postgres_reachable
    command:
      "psql -h localhost -U db_user -d myapp_test -c 'select 1' >/dev/null 2>&1"
    required: false

test_selector:
  enabled: true
  include_patterns:
    - spec/**/*_spec.rb
  command_template: "bundle exec rspec {test_file}"

candidate_detection:
  max_commits: 300
  keywords:
    - fix
    - bug

classification:
  good_exit_codes: [0]
  bad_exit_codes: [1]
  inconclusive_patterns:
    - "No examples found"
    - "PG::ConnectionBad"

search:
  max_back_steps: 25

output:
  path: outputs/regression_results.jsonl
```

Worked layouts under **`profiles/mastodon/`** (see repository root). Docker
profiles use **`.env`** for **`PROJECT_REPO_PATH`**; see **ARCHITECTURE.md**.
