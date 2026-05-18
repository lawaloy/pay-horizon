# Dev scripts

Small helpers for inspecting runs and caches. Run from the **repository root**,
e.g. `python scripts/peek/peek_row.py`.

| Path           | Purpose                                                                                                                                |
| -------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| `run_scan.ps1` | Windows: run `payhorizon scan --profile …` with a durable process + combined log (any profile / stack); `-Foreground` for this console |
| `peek/`        | Inspect JSONL rows, evaluation cache, heuristics                                                                                       |
| `summarize/`   | Aggregate scan / chain / run output                                                                                                    |
| `probe/`       | STDERR splits, timing dumps                                                                                                            |

These are **not** installed with the `payhorizon` package; they stay plain
scripts.
