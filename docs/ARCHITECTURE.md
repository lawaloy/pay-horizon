# Architecture & internals

How Payhorizon is laid out, how **LocalRunner** vs **DockerRunner** work, where
the target repo path is defined, and how commands flow through the stack.

## Architecture overview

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

## Project structure

Repository layout (**`profiles/<project>/`** = one folder per **target
codebase** you mine; **`mastodon/`** is only an **example** Rails starter you
can copy):

```text
payhorizon/
├── README.md
├── pyproject.toml                   # package metadata & deps (pip install -e '.[dev]')
├── requirements.txt                 # minimal runtime pin (see pyproject comment)
├── docs/                              # contributor & onboarding guides
│   ├── QUICK_START.md, SETUP_GUIDE.md
│   └── ARCHITECTURE.md, CLI.md, PROFILES.md, DEVELOPMENT.md
│
├── scripts/                           # ad-hoc diagnostics (not on PYTHONPATH)
│   ├── peek/                        # JSONL / cache inspection
│   ├── summarize/                   # rollups of scans & heuristics
│   └── probe/                       # stderr / timing helpers
│
├── payhorizon/                      # Orchestrator Python package
│   ├── cli/                           # argparse + command entrypoints (`main`, `commands/`)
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

## Environment runners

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

## Technical details

### Path resolution

Profiles use relative paths (e.g. `../../your_rails_app`) that resolve relative
to the profile file location, plus `${ENV_VAR}` expansion and `~` for home.

### Command execution

1. Profile specifies a command template such as `bundle exec rspec {test_file}`
   or `bundle exec rspec {test_files}` (batched specs in one process).
2. CLI substitutes variables from the test selector (paths are shell-quoted as
   needed).
3. Adapter applies any project-specific normalization (e.g. `ruby -S` for
   Windows-target Ruby tooling).
4. Runner executes in target environment (subprocess or container). Optional
   `runtime.command_timeout_seconds` wraps each invocation; timeouts surface as
   exit code **124**.

### Dynamic test selection

When `test_selector.enabled: true`:

- Detects changed files in commits
- Filters files matching `include_patterns` (e.g. `spec/**/*_spec.rb`)
- Substitutes into `command_template` (`{test_file}`, `{test_files}`, etc.)
- Profiles don't need to hardcode test lists

YAML field reference and examples: **[PROFILES.md](PROFILES.md)**. Command
reference: **[CLI.md](CLI.md)**.
