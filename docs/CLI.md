# CLI reference

Common invocations and a compact summary of subcommands. For first-time
environment setup, see **[SETUP_GUIDE.md](SETUP_GUIDE.md)** or
**[QUICK_START.md](QUICK_START.md)**.

## Typical flow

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

## Subcommand summary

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
