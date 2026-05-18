# Development

## Run tests

```bash
python -m pytest tests/ -q
```

Optional **real-checkout** smoke: set `PAYHORIZON_E2E_REPO` to an absolute git
path — see [`tests/integration/README.md`](../tests/integration/README.md).

## Test coverage

- Unit tests for: profiles, runners, git repo (mocked runner), test selection,
  command execution, probes, doctor, ruby tooling, rails adapter, dataset JSONL
  helpers, candidate detection filters.
- Integration tests default off: **`tests/integration/`** runs against a host
  clone when env vars are set (see README there). Ordinary `pytest tests/` skips
  them so CI stays hermetic unless you wire those variables.

## Markdown documentation

Contributors should keep prose and tables consistent with the repo:

- **Lint:** [`.markdownlint-cli2.jsonc`](../.markdownlint-cli2.jsonc) is the
  source of truth (line length, table style, ignores for caches). From the repo
  root:

```bash
npx markdownlint-cli2 "**/*.md"
```

- **Format** (optional but keeps `MD013` happy on normal paragraphs):
  [`.prettierrc.json`](../.prettierrc.json) pins `printWidth` / `proseWrap`;
  [`.prettierignore`](../.prettierignore) skips local envs and `outputs/`. From
  the repo root:

```bash
npx prettier --write "**/*.md"
```

No `package.json` is required: **`npx`** downloads the CLIs on demand. In **VS
Code / Cursor**, install the workspace-recommended extensions (see
[`.vscode/extensions.json`](../.vscode/extensions.json)) so the editor uses the
same Markdown linter config and Prettier defaults.

CI runs **`pytest`** and **`markdownlint-cli2`** on pull requests; see
[`.github/workflows/ci.yml`](../.github/workflows/ci.yml).
