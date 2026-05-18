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

## Documentation hub

| Doc                                              | Purpose                                                 |
| ------------------------------------------------ | ------------------------------------------------------- |
| **[docs/QUICK_START.md](docs/QUICK_START.md)**   | Prerequisites & short setup                             |
| **[docs/SETUP_GUIDE.md](docs/SETUP_GUIDE.md)**   | Full walk-through (smoke vs Docker, troubleshooting)    |
| **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** | Repo layout, runners, **`repo_path`**, how commands run |
| **[docs/CLI.md](docs/CLI.md)**                   | Command reference & subcommands                         |
| **[docs/PROFILES.md](docs/PROFILES.md)**         | Probes & YAML examples                                  |
| **[docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)**   | Tests & Markdown tooling                                |

## Quick start

**New developers:** start with **[docs/SETUP_GUIDE.md](docs/SETUP_GUIDE.md)**.

**Profile paths** use **`profiles/<project>/<signal>.yaml`** (one folder per
codebase). Example layout: **[`profiles/mastodon/`](profiles/mastodon/)**
(`smoke.yaml`, `changed_tests.yaml`).

### Minimum requirements

- Python 3.12+
- Git
- The target project's runtime (e.g. Ruby + Bundler for Rails)

### Diagnose (recommended first)

```bash
python -m payhorizon.cli doctor --profile profiles/<project>/<signal>.yaml
```

### Run a scan

```bash
python -m payhorizon.cli scan --profile profiles/<project>/smoke.yaml
```

Rails-style docker profile:

```bash
python -m payhorizon.cli scan --profile profiles/<project>/changed_tests.yaml
```

### Clone, batch, and Docker stack

**What each does:** **`clone`** clones `workspace.upstream` into the profile’s
resolved repo path; **`scan`** runs the regression pipeline (writes JSONL);
**`up`** / **`down`** start or stop the Docker Compose stack for **docker**
profiles. Full table (including **`doctor`**, **`dataset`**, flags):
**[docs/CLI.md](docs/CLI.md)**.

```bash
python -m payhorizon.cli clone --profile profiles/<project>/<signal>.yaml

python -m payhorizon.cli clone --profiles-list examples/batch/projects.in.example
python -m payhorizon.cli scan  --profiles-list examples/batch/projects.in.example

python -m payhorizon.cli up   --profile profiles/<project>/<signal>.yaml
python -m payhorizon.cli down --profile profiles/<project>/<signal>.yaml
```

Docker **`up`/`down`** uses **`runtimes/<runtime.framework>/`** and the sibling
**`<signal>.env`** file. More detail:

- **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**
- **[runtimes/README.md](runtimes/README.md)**.

---

## Contributing

Tests and Markdown standards: **[docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)**.
