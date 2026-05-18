# Payhorizon

Payhorizon is **regression intelligence for production codebases**: you describe
the checkout, runtime, and how to validate changes in a YAML **profile**; the
CLI proposes candidate fix commits, runs your **signals** (tests or probes),
walks history to localize when behavior broke, and writes **JSONL** your team
can plug into CI, dashboards, or internal tooling. Run on the host or in
**Docker**—the product is **stack-agnostic**; only the profile pins Ruby, Node,
etc.

The core pipeline is:

```text
candidate fixing commit -> evaluate behavior -> search backward -> write regression result
```

## Quick Start

**New developers:** See [SETUP_GUIDE.md](docs/SETUP_GUIDE.md) for complete setup
instructions.

**Profile paths** use **`profiles/<project>/<signal>.yaml`**: one folder per
codebase under **`profiles/<project>/`**. The repo includes a ready-made Rails
example under **[`profiles/mastodon/`](profiles/mastodon/)** (`smoke.yaml`,
`changed_tests.yaml`) you can clone as a template; the product model is
**`profiles/<project>/`**, not Mastodon-specific.

### Minimum Requirements

- Python 3.12+
- Git
- The target project's runtime (e.g. Ruby + Bundler for Rails projects)

### Diagnose a profile (recommended first step)

```bash
python -m payhorizon.cli doctor --profile profiles/<project>/<signal>.yaml
```

`doctor` validates the repo path, the runtime, and every declared probe. If
something is missing (Ruby, Bundler, gems, services), you see exactly which
probe failed instead of a JSONL full of `INCONCLUSIVE` rows. `scan` runs the
same checks as a pre-flight gate by default.

### Run a Simple Profile

```bash
python -m payhorizon.cli scan --profile profiles/<project>/smoke.yaml
```

### Run Real Tests (Rails-style example)

```bash
python -m payhorizon.cli scan --profile profiles/<project>/changed_tests.yaml
```

### Clone a target repo declared in a profile

```bash
python -m payhorizon.cli clone --profile profiles/<project>/<signal>.yaml
```

Thin convenience helper: reads `workspace.upstream` from the profile and runs
`git clone` into the resolved `repo_path`.

### Batch several profiles

```bash
python -m payhorizon.cli clone --profiles-list examples/batch/projects.in.example
python -m payhorizon.cli scan  --profiles-list examples/batch/projects.in.example
```

One YAML path per line (`#` comments and blank lines allowed). Relative paths
resolve against the list file’s directory. Optional: `--fail-fast` with `scan`
stops after the first non-zero exit. Example list:
`examples/batch/projects.in.example`.

### Bring up / tear down a docker runtime stack

```bash
python -m payhorizon.cli up   --profile profiles/<project>/<signal>.yaml
python -m payhorizon.cli down --profile profiles/<project>/<signal>.yaml
```

For docker-runtime profiles only. Reads the profile, finds the matching template
under `runtimes/<runtime.framework>/`, finds the per-profile env file by
convention (`<profile>.env`), and shells out to `docker compose up -d --build`
(or `down`). Pass `-v` / `--volumes` to `down` to also remove the bundle cache
and Postgres data volumes.

---

## Architecture Overview

Payhorizon uses an **environment runner abstraction** so the orchestrator and
the test command can run in whatever context the profile declares:

- **LocalRunner**: execute commands as host subprocesses (Linux/Mac/CI workers
  with the target's tooling installed natively). Default.
- **DockerRunner**: execute commands inside a long-running container via
  `docker exec` (see `runtimes/` templates). The recommended path for Windows
  users and for reproducible Rails-style stacks without a native host install.

Profiles describe _what_ to test. The runtime is configured separately, and all
git + signal commands are routed through whichever runner the profile selects —
meaning the orchestrator never reaches into the repo via the local filesystem on
its own.

---

## Project Structure

Repository layout (**`profiles/<project>/`** = one folder per **target
codebase** you mine; **`mastodon/`** is only an **example** Rails starter you
can copy):

```text
payhorizon/
├── README.md
├── pyproject.toml                   # package metadata & deps (pip install -e '.[dev]')
├── requirements.txt                 # minimal runtime pin (see pyproject comment)
├── docs/                              # contributor & onboarding guides
│   ├── SETUP_GUIDE.md
│   └── QUICK_START.md
│
├── scripts/                           # ad-hoc diagnostics (not on PYTHONPATH)
│   ├── peek/                        # JSONL / cache inspection
│   ├── summarize/                   # rollups of scans & heuristics
│   └── probe/                       # stderr / timing helpers
│
├── payhorizon/                      # Orchestrator Python package
│   ├── cli.py                         # scan, doctor, clone, up, down, dataset
│   ├── evaluation.py                  # evaluation hooks used by adapters / scan
│   ├── core/                          # orchestration internals (subpackages by concern)
│   │   ├── base/                      # models, path glob, trial aggregation
│   │   ├── runner/                    # subprocess + LocalRunner / DockerRunner
│   │   ├── vcs/                       # git, worktrees, pinned PR candidates
│   │   ├── config/                    # profile YAML, batch project lists
│   │   ├── mining/                    # candidate detection, scan pipeline, regression search, cache
│   │   ├── dataset/                   # JSONL writer + catalog helpers
│   │   ├── lifecycle/                 # compose up/down, secret auto-seed
│   │   ├── diagnostics/               # doctor, probes
│   │   └── recovery/                  # adapter recovery DAG
│   │
│   └── adapters/
│       ├── registry.py, base.py, command_adapter.py
│       ├── rails/                     # Rails / RSpec (+ ruby_tooling for Windows quirks)
│       └── python/, node/, java/      # scaffold packages for future targets
│
├── profiles/
│   ├── mastodon/                      # example Rails target (reference layout)
│   │   ├── smoke.yaml                 # lightweight git/status-style profile
│   │   ├── changed_tests.yaml         # full docker + RSpec + dynamic selector
│   │   ├── rspec_sample.yaml          # optional smaller RSpec experiments
│   │   └── changed_tests.env.example  # template: PROJECT_REPO_PATH, DB, … (copy to sibling .env locally)
│   │
│   └── <project>/                     # add one directory per additional codebase
│       ├── <signal>.yaml
│       └── <signal>.env.example, .env (optional)
│
├── runtimes/                          # framework stacks (mostly Docker Compose)
│   ├── rails/
│   │   ├── Dockerfile
│   │   ├── docker-compose.yml
│   │   └── README.md
│   └── README.md                      # how templates relate to profiles
│
├── examples/
│   └── batch/
│       └── projects.in.example        # profiles-list file format
│
├── outputs/                           # JSONL sinks (see profile output.path)
│   └── …                              # e.g. outputs/rails/<project>/….
│
└── tests/
    ├── conftest.py
    ├── core/                         # unit tests for payhorizon.core
    ├── cli/                          # CLI entry smoke tests
    ├── adapters/                     # Rails adapter & tooling tests
    ├── integration/                  # optional real-repo e2e (env-gated)
    └── fixtures/
```

Run **`python -m pytest tests/ -q`** from the repo root.

---

## Environment Runners

### LocalRunner (default)

- **Use case**: Linux/Mac dev boxes, CI workers, or Windows-native targets.
- **Setup**: install the target project's runtime natively (Ruby for Rails,
  Python for pytest, etc.). For Rails-on-Postgres workloads: Ruby + Bundler +
  Postgres + Redis (or rely on Docker; see DockerRunner below).
- **Profile**: `runtime: type: local`

### DockerRunner

- **Use case**: Windows users; cross-platform reproducibility; CI parity.
- **Setup**: Docker Desktop or Docker Engine, plus a brought-up compose stack.
  The Rails template lives at `runtimes/rails/` and is shared across Rails
  projects; per-project values come from `profiles/<profile>.env`.
- **Profile**: `runtime: { type: docker, container: <container-name> }`.
- **Mechanics**: every command (git, probes, signals, RSpec) is run via
  `docker exec` into the named container. The container runs `sleep infinity` so
  we don't pay container startup cost per command.

---

## Where the target repo path comes from

The path lives in different places depending on the runtime, on purpose:

### Docker-runtime profiles (the recommended path)

The per-profile `.env` (sibling to the profile YAML, gitignored) is the **single
source of truth**. Compose reads `PROJECT_REPO_PATH` to bind-mount the host repo
at `/workspace`, and Payhorizon derives `project.repo_path` from the same value
when loading the profile. The YAML intentionally does not declare `repo_path`
for docker profiles.

```yaml
# profiles/<project>/<signal>.yaml
project:
  name: myapp
  type: rails
  branch: main
  # NO repo_path here. PROJECT_REPO_PATH from the .env wins.
runtime:
  type: docker
  framework: rails
  container: payhorizon-myapp-runtime # must match `${PROJECT}` from .env (compose names the container)
```

```bash
# profiles/<project>/<signal>.env  (gitignored)
PROJECT=myapp
PROJECT_REPO_PATH=/Users/you/Projects/your-rails-app
...
```

### Local-runtime profiles

There is no `.env` (nothing for compose to consume), so the YAML's
`project.repo_path` is the source of truth. It supports `~`, `${ENV_VAR}`, and
relative paths (resolved against the profile file's directory). When omitted,
the tool derives `<workspace.repos_root>/<project.name>`.

```yaml
project:
  name: example_rails_app
  repo_path: ../../../your_rails_app
runtime:
  type: local
```

`python -m payhorizon.cli clone --profile <p>` uses `workspace.upstream` to
populate the target on a new machine, into whichever path resolves above.

---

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

---

## Creating a Profile

### Minimal Example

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

### Full Example (Rails)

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

---

## Running Payhorizon

```bash
# Diagnose first (recommended)
python -m payhorizon.cli doctor --profile profiles/<project>/<signal>.yaml

# Mine regressions (runs doctor as pre-flight by default)
python -m payhorizon.cli scan --profile profiles/<project>/<signal>.yaml

# Skip the gate if you really want to push through (flag only; no value after it)
python -m payhorizon.cli scan --profile profiles/<project>/<signal>.yaml --skip-doctor

# Append to the profile's output JSONL instead of truncating (checkpoint-style)
python -m payhorizon.cli scan --profile profiles/<project>/<signal>.yaml --resume
```

### Subcommand summary

| Command                                               | Purpose                                                                                                                              |
| ----------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| `doctor --profile <p>`                                | Pre-flight check: repo present, runtime reachable, probes pass. Exit 0 on healthy, non-zero otherwise.                               |
| `scan --profile <p>`                                  | Mine regressions for the profile. Runs doctor first unless `--skip-doctor`. Optional `--resume` appends to the profile output JSONL. |
| `scan --profiles-list <file>`                         | Run `scan` once per profile path in the list (batch). Optional `--fail-fast` stops after the first failing profile.                  |
| `clone --profile <p>`                                 | `git clone` the profile's `workspace.upstream` into the resolved `repo_path`.                                                        |
| `clone --profiles-list <file>`                        | Run `clone` for every profile in the list.                                                                                           |
| `up --profile <p>`                                    | `docker compose up` for docker profiles (`--no-build` skips image build).                                                            |
| `down --profile <p>`                                  | `docker compose down`; add `-v` / `--volumes` to remove named volumes.                                                               |
| `dataset validate --jsonl <file>`                     | Check mined JSONL rows for required fields (`--max-messages` caps reported issues).                                                  |
| `dataset summarize --jsonl <file>`                    | Count rows by `status`.                                                                                                              |
| `dataset merge --output <dest> <src>... [--truncate]` | Concatenate JSONL sources into `dest` (append unless `--truncate`).                                                                  |

---

## Development

### Run Tests

```bash
python -m pytest tests/ -q
```

Optional **real-checkout** smoke: set `PAYHORIZON_E2E_REPO` to an absolute git
path — see [`tests/integration/README.md`](tests/integration/README.md).

### Test Coverage

- Unit tests for: profiles, runners, git repo (mocked runner), test selection,
  command execution, probes, doctor, ruby tooling, rails adapter, dataset JSONL
  helpers, candidate detection filters.
- Integration tests default off: **`tests/integration/`** runs against a host
  clone when env vars are set (see README there). Ordinary `pytest tests/` skips
  them so CI stays hermetic unless you wire those variables.

### Markdown documentation

Contributors should keep prose and tables consistent with the repo:

- **Lint:** [`.markdownlint-cli2.jsonc`](.markdownlint-cli2.jsonc) is the source
  of truth (line length, table style, ignores for caches). From the repo root:

```bash
npx markdownlint-cli2 "**/*.md"
```

- **Format** (optional but keeps `MD013` happy on normal paragraphs):
  [`.prettierrc.json`](.prettierrc.json) pins `printWidth` / `proseWrap`;
  [`.prettierignore`](.prettierignore) skips local envs and `outputs/`. From the
  repo root:

```bash
npx prettier --write "**/*.md"
```

No `package.json` is required: **`npx`** downloads the CLIs on demand. In **VS
Code / Cursor**, install the workspace-recommended extensions (see
[`.vscode/extensions.json`](.vscode/extensions.json)) so the editor uses the
same Markdown linter config and Prettier defaults.

---

## Technical Details

### Path Resolution

Profiles use relative paths (e.g., `../../your_rails_app`) that resolve relative
to the profile file location, plus `${ENV_VAR}` expansion and `~` for home.

### Command Execution

1. Profile specifies a command template such as `bundle exec rspec {test_file}`
   or `bundle exec rspec {test_files}` (batched specs in one process).
2. CLI substitutes variables from the test selector (paths are shell-quoted as
   needed).
3. Adapter applies any project-specific normalization (e.g. `ruby -S` for
   Windows-target Ruby tooling).
4. Runner executes in target environment (subprocess or container). Optional
   `runtime.command_timeout_seconds` wraps each invocation; timeouts surface as
   exit code **124**.

### Dynamic Test Selection

When `test_selector.enabled: true`:

- Detects changed files in commits
- Filters files matching `include_patterns` (e.g., `spec/**/*_spec.rb`)
- Substitutes into `command_template` (`{test_file}`, `{test_files}`, etc.)
- Profiles don't need to hardcode test lists

---

## For More Details

See [SETUP_GUIDE.md](docs/SETUP_GUIDE.md) for:

- **`profiles/<project>/`** layout, **smoke** vs **docker test-stack** steps,
  **`PROJECT`** / `.env` naming
- **`up`**, **`doctor`**, **`scan`**, dataset commands, troubleshooting
- Optional bundled Rails demo (**`profiles/mastodon/`**) mapped to placeholders

YAML tuning (`candidate_detection`, timeouts, search):
**[README.md](README.md)**; worked YAML shapes: **`profiles/<project>/`** (
**`profiles/mastodon/`** is only a Rails starter).

See [QUICK_START.md](docs/QUICK_START.md) for a one-page prerequisite checklist.
