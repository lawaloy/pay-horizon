# Payhorizon Setup Guide

This guide is the **canonical walk-through** for new users on any OS. Prefer
[QUICK_START.md](QUICK_START.md) for a one-page checklist.

You configure **one target codebase per folder** under **`profiles/<project>/`**
(signals as YAML files such as **`smoke.yaml`**, **`changed_tests.yaml`**,
etc.). That pattern scales to any project you add; this repo ships **one**
ready-made Rails reference under **`profiles/mastodon/`** only as a copy-paste
starter—replace **`<project>`** with your slug everywhere below when you use
your own tree.

---

## 1. What you need

| Goal                                                                           | Python 3.12+ & Git | Docker                                 | Target repo clone                        |
| ------------------------------------------------------------------------------ | ------------------ | -------------------------------------- | ---------------------------------------- |
| Try Payhorizon with a **smoke-style** profile (no app runtime)                 | Yes                | No                                     | Recommended (git history + working tree) |
| Run **full scans** with **real tests** (e.g. Rails + RSpec via docker profile) | Yes                | Yes (Rails stack in this walk-through) | **Required**                             |

- **Smoke-style profile:** Git + a checkout of **your** target; signal is
  usually a cheap command (e.g. `git status`). No database required for the
  bundled smoke **pattern**.

- **Full stack scans:** A **`changed_tests`‑style** profile with
  **`runtime: docker`**, **`runtimes/rails/`**, and a per-profile **`.env`**.
  Windows and macOS use the **same** commands as Linux if Docker is installed.

---

## 2. Pointing profiles at your checkout (no forced layout)

There is **no required** directory tree. The target only needs to be a normal
git clone that your profile can reach.

**Absolute paths** — Often the least ambiguous: set **`PROJECT_REPO_PATH`** in
your gitignored **`profiles/<project>/<signal>.env`** (Docker) or
**`project.repo_path`** in YAML (**local**). Each machine can differ; those
values do not need to live in tracked Git.

**Relative paths** — Supported for YAML **`repo_path`** and for
**`PROJECT_REPO_PATH`** in **`.env`**: they resolve from the profile file
directory (`profiles/<project>/`), with **`~`** and **`${ENV_VAR}`** expansion
where applicable. Useful for shorter shared templates; anyone with a different
tree still overrides in local **`.env`**.

**`payhorizon up`** resolves Docker **`PROJECT_REPO_PATH`** to an absolute path
before calling Compose so bind mounts stay consistent with **`doctor`** /
**`scan`**.

_Optional illustration_ (one possible layout, not prescriptive):

```text
parent/
├── payhorizon/
└── my-app/          # your clone; point here with absolute or relative paths as you prefer
```

---

## 3. Install Payhorizon once

### 3.1 Python and Git

**Windows (PowerShell, winget optional):**

```powershell
winget install Python.Python.3.12 Git.Git
```

**macOS (Homebrew):**

```bash
brew install python@3.12 git
```

**Linux (apt example):**

```bash
sudo apt install python3.12 python3.12-venv git
```

### 3.2 Virtualenv and dependencies

From the **`payhorizon`** root:

```bash
python -m venv .venv
```

Activate it:

- **Windows PowerShell:** `.\.venv\Scripts\Activate.ps1`

- **bash/zsh:** `source .venv/bin/activate`

Then:

```bash
pip install -e '.[dev]'
```

Use single quotes around `.[dev]` on **PowerShell**; double quotes make `[dev]`
a wildcard pattern.

### 3.3 Optional: confirm the codebase

```bash
python -m pytest tests/ -q
```

No Ruby or Postgres required for these tests.

---

## 4. Path A — Smoke test (~5 minutes)

You only prove that **Git + `scan`** work; there is **no** full app test stack
in a typical smoke profile.

1. Add **`profiles/<project>/smoke.yaml`** (copy from an existing project folder
   or start from a minimal profile). Point **`project.repo_path`** at your clone
   (or use **`workspace.upstream`** +
   **`python -m payhorizon.cli clone --profile ...`**).

2. Run:

   ```bash
   python -m payhorizon.cli doctor --profile profiles/<project>/smoke.yaml

   python -m payhorizon.cli scan   --profile profiles/<project>/smoke.yaml
   ```

3. Open the JSONL path in **`output.path`** inside that YAML.

Always run **`doctor`** first when something fails—it runs the same cheap probes
**`scan`** uses as a gate.

---

## 5. Path B — Real tests (Docker + Rails template, typical RSpec flow)

First run can take **30–60 minutes** while gems install and services stabilize.
This section assumes a profile shaped like **`changed_tests.yaml`** next to
**`changed_tests.env`**; adjust **`<signal>`** if you use another file name.

### 5.1 Prereqs

- **Docker daemon running** — On Windows/Mac, **start Docker Desktop** and wait
  until **`docker ps`** succeeds in your terminal before **`up`**, **`doctor`**,
  or **`scan`**. Payhorizon will try launching Docker Desktop once on Windows if
  the daemon is down, then wait up to about two minutes; if it still fails,
  start Docker manually and retry.

- Docker Desktop (Windows/Mac) or Docker Engine (Linux)

- Target checkout on disk where **`PROJECT_REPO_PATH`** in your **`.env`**
  points (or matching YAML **`repo_path`** for local profiles); path rules are
  in [section 2](#2-pointing-profiles-at-your-checkout-no-forced-layout). For
  **full Docker-backed scans** (RSpec on changed specs, sandwich/bisect search,
  structured JSONL), use a profile like
  **`profiles/mastodon/changed_tests.yaml`** — not a smoke profile that only
  runs **`git status`**.

### 5.2 Env file (local only, not committed)

```bash
cp profiles/<project>/<signal>.env.example profiles/<project>/<signal>.env
```

Edit **`PROJECT`**, **`PROJECT_REPO_PATH`**, **`RUBY_VERSION`**, DB settings,
and any secrets your app needs.
**`profiles/**/_.env`** is gitignored; tracked **`_.env.example`\*\* files
document the shape for the team.

### 5.3 Bring up the stack

From **`payhorizon`** root:

```bash
python -m payhorizon.cli up --profile profiles/<project>/<signal>.yaml
```

Prefer this wrapper over raw **`docker compose`**: it injects a **resolved**
absolute **`PROJECT_REPO_PATH`**. If you invoke Compose manually from
**`runtimes/rails/`**, use an **absolute** **`PROJECT_REPO_PATH`** or bind
mounts can disagree with profile-relative paths.

### 5.4 One-time setup inside the runtime container

The runtime container name is **`payhorizon-<PROJECT>-runtime`**, where
**`PROJECT`** is the slug in your **`.env`**. Example: if **`PROJECT=acme`**,
run:

```bash
docker exec payhorizon-acme-runtime bundle install

docker exec payhorizon-acme-runtime bin/rails db:test:prepare
```

(Adapt commands if your stack is not stock Rails—probes in the profile should
match what you run.)

### 5.5 Diagnose and scan

```bash
python -m payhorizon.cli doctor --profile profiles/<project>/<signal>.yaml

python -m payhorizon.cli scan   --profile profiles/<project>/<signal>.yaml
```

Use **`--resume`** on **`scan`** to append to the same JSONL after an
interruption.

Summarize whatever file **`output.path`** names, for example:

```bash
python -m payhorizon.cli dataset summarize --jsonl outputs/rails/<project>/changed_tests.jsonl

python -m payhorizon.cli dataset validate --jsonl outputs/rails/<project>/changed_tests.jsonl
```

### 5.6 Tear down (optional)

```bash
python -m payhorizon.cli down --profile profiles/<project>/<signal>.yaml
```

Add **`--volumes`** to drop Postgres/Redis/gem-cache volumes as well (**slower**
next **`up`**):

```bash
python -m payhorizon.cli down --profile profiles/<project>/<signal>.yaml --volumes
```

---

## 6. Path C — Rails on the host (`runtime: local`)

On **Linux or macOS**, if you already run the target’s test suite natively
(Ruby, Bundler, DB, etc.), you can mirror the **`changed_tests`** ideas with
**`runtime: local`** and **`project.repo_path`** in YAML. **`doctor`** surfaces
missing tools before **`scan`** walks history.

Windows users should prefer **Path B (Docker)** unless you maintain a full
native Linux-style stack for that app.

---

## 7. Useful CLI flags

| Flag / command                     | Meaning                                                             |
| ---------------------------------- | ------------------------------------------------------------------- |
| `doctor --profile <p>`             | Run probes only; does not run **`scan`**                            |
| `scan --profile <p>`               | Runs **`doctor`** first unless **`--skip-doctor`**                  |
| `scan ... --resume`                | Append to the profile’s **`output.path`** JSONL                     |
| `dataset validate summarize merge` | Post-process JSONL from **`scan`** (**`--jsonl`** / **`--output`**) |

Run **`clone`** or **`scan`** on many profiles with **`--profiles-list`**
(**`examples/batch/projects.in.example`**).

---

## 8. Troubleshooting

1. **`python -m payhorizon.cli doctor --profile <your-profile>`** — read the
   failing probe name and stderr.

2. **`Pre-flight failed` during scan** — fix required probes (DB, Redis, gems,
   etc.) as declared in **your** profile.

3. **`Module not found` (Python)** — activate **`.venv`** and
   **`pip install -e '.[dev]'`**.

4. **`bundle: command not found`** on a **local** profile — use **Path B** or
   install Ruby/Bundler on the host.

5. **Very slow scans** — common when the app boots per run; use a profile that
   **batches** changed tests per commit (**`{test_files}`** in
   **`command_template`**) like the shipped Rails reference.

---

## 9. Reference (short)

### Where **`repo_path`** comes from

- **`runtime: docker`:** **`PROJECT_REPO_PATH`** in
  **`profiles/<project>/<signal>.env`** only (YAML usually omits **`repo_path`**
  on purpose).

- **`runtime: local`:** **`project.repo_path`** in YAML (**`~`**, **`${VAR}`**,
  paths relative to the profile file). Optional **`workspace.repos_root`** +
  **`clone`**.

More on adapters, **`search`**, and **`candidate_detection`** (YAML):
**[PROFILES.md](PROFILES.md)** · pipeline internals:
**[ARCHITECTURE.md](ARCHITECTURE.md)**.

### Adding a target codebase

1. Create **`profiles/<project>/`**.

2. Add **`*.yaml`** signals and, for docker runtimes, a tracked
   **`*.env.example`** + local **`*.env`**.

3. Reuse **`runtimes/rails/`** for Rails; new stack types:
   **[runtimes/README.md](../runtimes/README.md)**.

---

## 10. Bundled demos (optional)

This repository includes **`profiles/mastodon/`** as a **worked Rails+RSpec
example** only. If you use it unchanged, substitute **`mastodon`** for
**`<project>`** and **`changed_tests`** for **`<signal>`** in the commands
above; container name becomes **`payhorizon-mastodon-runtime`** when
**`PROJECT=mastodon`** in **`.env`**. Add **`profiles/<your-company>/`** for
every other codebase you mine—same mechanics, different YAML and env.

---

## 11. Who needs what?

| Role                                             | Typical path                                                    |
| ------------------------------------------------ | --------------------------------------------------------------- |
| New to the repo                                  | Sections **2–4** (smoke)                                        |
| Full **test-stack scans** (e.g. Rails in Docker) | Section **5**                                                   |
| Contributor                                      | Section **3** + **`pytest`** + [DEVELOPMENT.md](DEVELOPMENT.md) |
