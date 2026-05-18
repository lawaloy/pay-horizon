# Payhorizon Prerequisites & Setup - Quick Reference

Everything is keyed by **`profiles/<project>/<signal>.yaml`** — add
**`profiles/acme/`**, **`profiles/billing/`**, etc. as you onboard codebases.

**Worked example:** the repo ships **`profiles/mastodon/`** only as a full
Rails+RSpec scaffold you can copy; it is **not** the exclusive target.

## What Do I Actually Need to Install?

### Everyone (Required)

- Python 3.12+
- Git
- `pip install -e '.[dev]'` (editable install + pytest; runtime deps from
  `pyproject.toml`). Use **single quotes** on PowerShell so `[dev]` is not
  parsed as a wildcard.

### To run Rails/RSpec profiles natively (`runtime: local`)

```text
- Linux or macOS host (or a Linux CI worker) when the mined app expects it
- Whatever that app's README lists (often Ruby/Bundler/Postgres/Redis)
```

### Windows / Docker-based Rails stacks (common)

Use **`runtimes/rails/`** plus a **`runtime: docker`** profile. Compose + env
live beside each YAML (**`profiles/<project>/<signal>.env`**). **`docker exec`**
runs probes, tests, and recovery commands in the runtime container once the
stack is up. Copy **`profiles/<project>/`** from **`profiles/mastodon/`** or
another starter when adding a Rails target.

> **Note for `runtime: docker` profiles:** `git` history operations (`checkout`,
> `rev-list`, `diff-tree`, etc.) intentionally run on the **host**, not inside
> the container. This avoids Windows bind-mount filesystem races on
> `.git/index.lock` that otherwise break repeated checkouts during regression
> localization. That means **`git` must be on the host PATH** even for purely
> Docker-based profiles. `payhorizon doctor` will surface a missing host git as
> a probe failure, but installing `git` (Step 2 above) is the up-front fix.

---

## Installation in 5 Minutes

### 1. Install Python & Git

```powershell
# Windows
winget install Python.Python.3.12 Git.Git
```

```bash
# Linux/Mac: use your package manager
```

### 2. Clone & Setup Payhorizon

```bash
git clone <payhorizon-repo>
cd payhorizon
python -m venv .venv
. .venv/bin/activate    # PowerShell: .\.venv\Scripts\Activate.ps1
pip install -e '.[dev]'
```

### 3. Diagnose, then run a profile

```bash
# Smoke profile - no app runtime beyond git/python
python -m payhorizon.cli doctor --profile profiles/<project>/smoke.yaml
python -m payhorizon.cli scan   --profile profiles/<project>/smoke.yaml

# Full Rails docker profile (bring up compose first; see Scenario 3)
python -m payhorizon.cli doctor --profile profiles/<project>/changed_tests.yaml
python -m payhorizon.cli scan   --profile profiles/<project>/changed_tests.yaml
```

## What Profiles Do You Get?

| Profile pattern                         | Typical runtime                    | Prerequisites           |
| --------------------------------------- | ---------------------------------- | ----------------------- |
| `profiles/<project>/smoke.yaml`         | local                              | Python, Git             |
| `profiles/<project>/changed_tests.yaml` | usually docker (`runtimes/rails/`) | Docker + profile `.env` |

## For New Developers

### Scenario 1: "I just want to try Payhorizon"

```text
Install: Python 3.12, Git
Run:     profiles/<project>/smoke.yaml under your profiles/<project>/ folder
Time:    ~5 minutes
```

### Scenario 2: "I want a full Rails RSpec scan setup"

Prefer a **`changed_tests`**-style profile with **`runtime: docker`** and bring
up **`runtimes/rails/`**. See Scenario 3 for Windows; on Linux/macOS the same
Docker workflow works, or use **`runtime: local`** if Ruby/Postgres/Redis are
native.

### Scenario 3: "I'm on Windows and want Rails via Docker"

```text
Install:  Python 3.12, Git, Docker Desktop
          # Start Docker Desktop and wait until `docker ps` succeeds (required for real RSpec scans).
          # On Windows the CLI may launch Desktop once and wait ~2 min if the daemon was down.
Run:      cp profiles/<project>/<signal>.env.example profiles/<project>/<signal>.env
          # edit .env: PROJECT, PROJECT_REPO_PATH, DB creds, etc. (compare to any shipped *.env.example)
          python -m payhorizon.cli up --profile profiles/<project>/<signal>.yaml
          docker exec payhorizon-<PROJECT>-runtime bundle install    # PROJECT from .env (e.g. acme → payhorizon-acme-runtime)
          docker exec payhorizon-<PROJECT>-runtime bin/rails db:test:prepare
          python -m payhorizon.cli doctor --profile profiles/<project>/<signal>.yaml
          python -m payhorizon.cli scan   --profile profiles/<project>/<signal>.yaml
Time:     ~30-60 minutes for the first bundle install + db setup
```

Worked layout for copying: **`profiles/mastodon/`** +
**[Setup guide, section 10 — Bundled demos](SETUP_GUIDE.md#10-bundled-demos-optional)**.

## One-Page Setup Summary

| Step                    | What                                                      | Why                     | Time   |
| ----------------------- | --------------------------------------------------------- | ----------------------- | ------ |
| 1                       | Python 3.12+                                              | Payhorizon language     | 5 min  |
| 2                       | Git                                                       | Repository operations   | 2 min  |
| 3                       | Clone repo                                                | Get the code            | 1 min  |
| 4                       | `pip install -e '.[dev]'`                                 | Get dependencies        | 1 min  |
| 5                       | `python -m pytest tests/ -q`                              | Verify installation     | 1 min  |
| 6 (real RSpec patterns) | Docker stack (`runtimes/rails/`) or native Ruby toolchain | Typical Rails workloads | varies |

---

## Troubleshooting

| Error                                                              | Cause                        | Solution                                                                                   |
| ------------------------------------------------------------------ | ---------------------------- | ------------------------------------------------------------------------------------------ |
| `Python not found`                                                 | Python 3.12 not installed    | install Python 3.12                                                                        |
| `Git not found`                                                    | Git not installed            | install Git                                                                                |
| `Module not found`                                                 | Dependencies not installed   | `pip install -e '.[dev]'`                                                                  |
| `bundle: command not found`                                        | Ruby/Bundler missing on host | run `doctor` and install whatever it flags                                                 |
| `Pre-flight failed`                                                | A required probe didn't pass | read the failed probe's `description` and fix that one thing                               |
| `failed to connect to the docker API` / `dockerDesktopLinuxEngine` | Docker daemon not running    | Start Docker Desktop (or Linux `docker` service), wait until `docker ps` works, then retry |

`doctor` will tell you exactly which probe failed before you spend time on a
full scan.

---

## Environment Runners

Profiles declare which runner to use:

```yaml
runtime:
  type: local # subprocess on the host (default)
```

```yaml
runtime:
  type: docker # docker exec into a long-running compose-managed container
  container: payhorizon-<project>-runtime
```

The runner abstraction means `scan` and `doctor` route every command: git,
probes, signals, and test commands through the same code path, so a profile that
works on a Linux host today should work in Docker tomorrow without profile
changes.

---

## Files You Need to Know

| File                                    | What                                                | When to Edit                     |
| --------------------------------------- | --------------------------------------------------- | -------------------------------- |
| `profiles/*.yaml`                       | Test configuration                                  | Creating new test types          |
| `pyproject.toml`                        | Package metadata & dependencies                     | Adding libraries or CLI metadata |
| `docs/SETUP_GUIDE.md`                   | Detailed setup                                      | First-time setup                 |
| [docs/ARCHITECTURE.md](ARCHITECTURE.md) | Architecture & runners                              | Understanding the system         |
| `payhorizon/core/<area>/`               | Core logic (see [ARCHITECTURE.md](ARCHITECTURE.md)) | Contributing features            |
| `payhorizon/adapters/`                  | Project types                                       | Supporting new frameworks        |

---

## Next Steps After Installation

1. `python -m payhorizon.cli doctor --profile profiles/<project>/smoke.yaml`
2. `python -m payhorizon.cli scan --profile profiles/<project>/smoke.yaml`
3. Open the **`output.path`** from that profile's YAML
4. Optional:
   `python -m payhorizon.cli dataset validate --jsonl <that-output-path>`
5. Read [SETUP_GUIDE.md](SETUP_GUIDE.md) for the full walk-through
6. Add more folders under **`profiles/`** for each codebase you mine

---

## TL;DR

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
python -m payhorizon.cli doctor --profile profiles/<project>/smoke.yaml
python -m payhorizon.cli scan   --profile profiles/<project>/smoke.yaml
```

Try the shipped scaffold: replace **`<project>`** with **`mastodon`** if you are
using **`profiles/mastodon/smoke.yaml`** as-is.
