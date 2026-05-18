# Real-repository E2E tests

Default `pytest tests/` **skips** these: they need a real clone on disk.
`cli.scan()` checks out commits while working and restores the starting `HEAD`
in a `finally` block.

## Quick wiring check (no candidates, seconds)

Proves `scan()` runs with `LocalRunner`, real `git`, and a real working
tree—without walking history.

```bash
# Windows PowerShell
$env:PAYHORIZON_E2E_REPO = "C:\path\to\mastodon"   # or any git repo
python -m pytest tests/integration/test_real_repo_e2e.py::test_e2e_real_repo_scan_wiring -q
```

## Full scan pass (real candidates, can be slow)

Uses the same lightweight **`type: command`** signal as smoke
(`git status --short`). You will get mostly `SKIPPED_*` / `NOT_FOUND` rows on a
normal repo, but the **full localization pipeline** runs for each heuristic
candidate against a real tree.

```bash
$env:PAYHORIZON_E2E_REPO = "C:\path\to\mastodon"
$env:PAYHORIZON_E2E_MINE = "1"
# optional: branch, depth, output path
$env:PAYHORIZON_E2E_BRANCH = "main"
$env:PAYHORIZON_E2E_MAX_COMMITS = "8"
python -m pytest tests/integration/test_real_repo_e2e.py::test_e2e_real_repo_mining -q
```

For **RSpec + Docker** the profile and env are the same as manual `scan`; those
runs are not automated here (lengthy, machine-specific). Use
`profiles/mastodon/changed_tests.yaml` and your stack as documented in
`docs/SETUP_GUIDE.md`.

## Environment variables

| Variable                     | Required    | Meaning                                                |
| ---------------------------- | ----------- | ------------------------------------------------------ |
| `PAYHORIZON_E2E_REPO`        | Yes for E2E | Absolute path to an existing git checkout              |
| `PAYHORIZON_E2E_MINE`        | No          | Set to `1` to run the full-scan test (not just wiring) |
| `PAYHORIZON_E2E_BRANCH`      | No          | Branch to scan (default `main`)                        |
| `PAYHORIZON_E2E_MAX_COMMITS` | No          | Candidate window (default `12` for full scan)          |
| `PAYHORIZON_E2E_SKIP_DOCTOR` | No          | `1` (default) skips `doctor` before `scan`             |
