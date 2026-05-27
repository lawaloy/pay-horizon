"""`payhorizon scan` orchestration loop."""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from payhorizon.adapters.registry import get_adapter
from payhorizon.core.config.profile import ProfileError, load_profile
from payhorizon.core.dataset.dataset_writer import DatasetWriter
from payhorizon.core.diagnostics.doctor import diagnose, render_report
from payhorizon.core.lifecycle.scan_lock import (
    ScanLockError,
    concurrent_scans_allowed,
    drop_scan_lock,
    take_scan_lock,
)
from payhorizon.core.mining.candidate_detector import CandidateFixDetector
from payhorizon.core.mining.scan_pipeline import (
    CandidatePipeline,
    PipelineConfig,
    PipelineEvent,
)
from payhorizon.core.mining.regression_search import RegressionSearch
from payhorizon.core.runner.docker_daemon import DockerUnavailableError
from payhorizon.core.vcs.git_repository import GitRepository
from payhorizon.core.vcs.pinned_candidate import (
    candidate_fix_from_oid,
    ensure_pr_merge_commit_local,
    github_repo_from_profile,
    parse_github_repo_arg,
    resolve_pr_to_merge_oid,
    resolve_ref_to_commit_oid,
    warn_if_not_branch_ancestor,
)
from payhorizon.core.mining.test_selector import (
    TestSelector,
    build_changed_tests_signal_command,
    resolve_companion_tests,
)

from payhorizon.cli.helpers import (
    build_evaluation_cache,
    build_git_runner,
    build_runner,
    ensure_runtime_up,
    prewarm_rails,
    restore_repository_head,
)


def scan(
    profile_path: str,
    skip_doctor: bool = False,
    resume: bool = False,
    *,
    candidate_commit: Optional[str] = None,
    candidate_pr: Optional[int] = None,
    github_repo: Optional[str] = None,
    pull_remote: str = "origin",
) -> int:
    """Mine regressions for a profile.

    Runs `doctor` as a pre-flight gate by default; pass ``skip_doctor=True``
    to bypass when you knowingly want to push through a degraded environment.

    With ``resume=True`` the JSONL output is **appended** rather than truncated
    before the run (checkpoint-style restarts against the same file).

    When ``candidate_commit`` or ``candidate_pr`` is set, the scan evaluates
    exactly that fixing commit (resolved merge commit for a PR) instead of
    enumerating recent history from ``candidate_detection``.
    """
    profile = load_profile(profile_path)

    # Defensive: if the docker runtime container isn't running, bring up the
    # stack before we hand work to a runner that would otherwise burn every
    # candidate against `No such container`. Idempotent for already-running
    # stacks (cheap inspect call, no compose invocation).
    try:
        ensure_runtime_up(profile, profile_path)
    except (DockerUnavailableError, RuntimeError) as exc:
        print(f"Error: {exc}")
        return 2

    runner = build_runner(profile)

    if not skip_doctor:
        report = diagnose(profile, runner)
        if not report.healthy:
            print(render_report(report))
            print()
            print(
                "Pre-flight failed. Fix the items above (or rerun with "
                "`--skip-doctor` to attempt the scan anyway)."
            )
            return 2
        if report.warnings or report.optional_failures:
            for w in report.warnings:
                print(f"WARNING: {w}")
            for r in report.optional_failures:
                print(f"WARNING: optional probe '{r.spec.name}' failed (continuing)")

    project = profile["project"]
    git_runner = build_git_runner(profile)
    repo = GitRepository(project["repo_path"], git_runner)
    adapter = get_adapter(project.get("type", "command"), runner)

    if not adapter.detect(repo.repo_path):
        print(f"Adapter '{adapter.name()}' did not detect a compatible project at {repo.repo_path}")
        return 2

    branch = project.get("branch", "main")
    original_ref = repo.current_commit()

    test_selector_config = profile.get("test_selector", {})
    test_selector = None
    test_command_template = "RAILS_ENV=test bundle exec rspec {test_file}"
    command_by_glob: Optional[List[Dict[str, Any]]] = None
    companion_tests_rules: Optional[List[Dict[str, Any]]] = None
    if test_selector_config.get("enabled", False):
        test_selector = TestSelector(include_patterns=test_selector_config.get("include_patterns"))
        test_command_template = test_selector_config.get(
            "command_template",
            test_command_template,
        )
        raw_by_glob = test_selector_config.get("command_by_glob")
        if isinstance(raw_by_glob, list):
            command_by_glob = raw_by_glob
        raw_companions = test_selector_config.get("companion_tests")
        if isinstance(raw_companions, list) and raw_companions:
            companion_tests_rules = raw_companions

    lock_path: Optional[Path] = None
    try:
        candidate_detection_cfg = profile.get("candidate_detection") or {}
        pin_meta: Optional[Dict[str, Any]] = None
        commit_pin = (candidate_commit or "").strip() if candidate_commit else ""

        if candidate_pr is not None:
            pr_n = int(candidate_pr)
            if github_repo:
                owner, repo_name = parse_github_repo_arg(github_repo)
            else:
                slug = github_repo_from_profile(profile)
                if not slug:
                    raise ProfileError(
                        "--candidate-pr requires a GitHub upstream URL in the profile "
                        "(workspace.upstream) or an explicit --github-repo OWNER/REPO."
                    )
                owner, repo_name = slug

            merge_oid, resolver_note, remote_hint = resolve_pr_to_merge_oid(
                repo,
                owner,
                repo_name,
                pr_n,
                pull_remote=pull_remote,
            )
            remotes_ordered = tuple(dict.fromkeys([remote_hint, pull_remote, "upstream"]))
            ensure_pr_merge_commit_local(
                repo,
                pr=pr_n,
                oid=merge_oid,
                remotes=remotes_ordered,
            )
            full_oid = resolve_ref_to_commit_oid(repo, merge_oid)

            ancestry_warn = warn_if_not_branch_ancestor(repo, full_oid, branch)
            if ancestry_warn:
                print(f"WARNING: {ancestry_warn}", flush=True)

            candidates = [
                candidate_fix_from_oid(
                    repo,
                    full_oid,
                    source=f"github_pr#{pr_n}",
                )
            ]
            slug_s = f"{owner}/{repo_name}"
            pin_meta = {
                "kind": "github_pr",
                "pr": pr_n,
                "github_repo": slug_s,
                "resolved_merge_oid": full_oid,
                "resolver": resolver_note,
                "pull_remote": pull_remote,
            }
            print(
                f"Pinned candidate: PR #{pr_n} ({slug_s}) -> {full_oid[:12]}… ({resolver_note})",
                flush=True,
            )
        elif commit_pin:
            full_oid = resolve_ref_to_commit_oid(repo, commit_pin)

            ancestry_warn = warn_if_not_branch_ancestor(repo, full_oid, branch)
            if ancestry_warn:
                print(f"WARNING: {ancestry_warn}", flush=True)

            candidates = [
                candidate_fix_from_oid(
                    repo,
                    full_oid,
                    source="cli.candidate_commit",
                )
            ]
            pin_meta = {
                "kind": "commit",
                "requested_ref": commit_pin,
                "resolved_oid": full_oid,
            }
            print(
                f"Pinned candidate: commit {full_oid[:12]}…",
                flush=True,
            )
        else:
            detector = CandidateFixDetector.from_config(
                candidate_detection_cfg, profile=profile
            )
            candidates = detector.find_candidates(
                repo,
                branch=branch,
                max_commits=candidate_detection_cfg.get("max_commits", 150),
            )

        output_cfg = profile.get("output") or {}
        output_path = output_cfg.get("path", "outputs/regressions.jsonl")
        if not concurrent_scans_allowed():
            try:
                lock_path = take_scan_lock(output_path, profile_path, repo.repo_path)
            except ScanLockError as exc:
                print(f"Error: {exc}", flush=True)
                return 2
        evidence_detail = output_cfg.get("evidence_detail", "full")
        persist_evidence_audit = output_cfg.get("persist_evidence_audit", "auto")
        scan_id = uuid.uuid4().hex
        writer = DatasetWriter(
            output_path,
            append=resume,
            evidence_detail=str(evidence_detail),
            persist_evidence_audit=str(persist_evidence_audit),
            scan_id=scan_id,
        )
        scan_started = datetime.now(timezone.utc).isoformat()

        signals = profile.get("signals", [])
        if not test_selector and not signals:
            raise ValueError("Profile must define at least one signal when test_selector is not enabled.")

        signal_name = signals[0]["name"] if signals else None

        # P1: persistent evaluation cache. Re-runs (after a hang, after
        # tightening max_back_steps, after tweaking a non-keyed setting like
        # output path) skip every probe whose inputs match a stored row.
        # Cache lives under outputs/<framework>/<profile>/cache/eval.json
        # by default; override via ``runtime.evaluation_cache.path`` in the
        # profile, or disable entirely via ``runtime.evaluation_cache.enabled: false``.
        eval_cache = build_evaluation_cache(profile, output_path)

        search = RegressionSearch(repo, adapter, profile, evaluation_cache=eval_cache)

        print(f"Repository: {repo.repo_path}")
        print(f"Branch/ref: {branch}")
        print(f"Adapter: {adapter.name()}")
        print(f"Signal: {signal_name or 'changed-tests'}")
        print(f"Candidates found: {len(candidates)}")

        prewarm_summary: Dict[str, Any] = {"enabled": False}
        if candidates:
            prewarm_summary = prewarm_rails(
                runner=runner,
                repo=repo,
                adapter=adapter,
                profile=profile,
                fix_commit=candidates[0].commit_hash,
            )

        max_back_steps = profile.get("search", {}).get("max_back_steps", 25)

        # P2: triage->deep two-phase pipeline with optional thread-pool
        # parallelism. Defaults to ``single_pass`` + 1 worker = the legacy
        # behaviour, so existing profiles run identically.
        pipeline_cfg = PipelineConfig.from_profile(profile)
        if pipeline_cfg.parallel and not RegressionSearch._use_isolated_workspaces(profile):
            print(
                "WARNING: pipeline parallelism requested "
                f"(triage_workers={pipeline_cfg.triage_workers}, "
                f"deep_workers={pipeline_cfg.deep_workers}) but "
                "`search.isolated_workspaces` is not enabled. Falling back "
                "to sequential execution to avoid checkout corruption."
            )
            pipeline_cfg = PipelineConfig(
                pipeline=pipeline_cfg.pipeline,
                triage_workers=1,
                deep_workers=1,
            )

        # Heuristic signal config: when enabled, candidates whose diff
        # touches JS/TS source get a ``generated_source_check`` signal
        # derived from the candidate's own diff (lines present at the fix
        # but absent at the parent become marker fingerprints). This
        # catches frontend regressions in seconds without ever running
        # Docker or hitting the Ruby version boundary -- the case where
        # test-based bisect bottoms out at INCONCLUSIVE_BISECT_BLOCKED.
        #
        # The heuristic is preferred (cost-aware) for any candidate where
        # markers can be derived. Candidates with no derivable markers
        # (e.g. backend-only fixes, or frontend changes too short to
        # fingerprint) fall back to the test-based signal as before.
        heuristic_cfg = (profile.get("heuristics") or {}).get("generated_source_check") or {}
        heuristic_enabled = bool(heuristic_cfg.get("enabled", False))
        heuristic_extensions = tuple(
            heuristic_cfg.get("source_extensions") or [".js", ".jsx", ".ts", ".tsx"]
        )
        heuristic_max_markers = int(heuristic_cfg.get("max_markers_per_file", 8) or 8)
        heuristic_max_files = int(heuristic_cfg.get("max_files", 12) or 12)
        # Per-signal-kind depth override: the heuristic costs ~1ms/probe (no
        # Docker, no Bundler, no rspec) so it can comfortably walk 5-10x
        # further than the test path. The test path is bounded by the Ruby
        # version-compat window (~175 on Mastodon); the heuristic doesn't
        # care about Ruby at all. Default: 10x the test depth, capped at 1000.
        heuristic_max_back_steps = int(
            heuristic_cfg.get("max_back_steps") or min(max_back_steps * 10, 1000)
        )

        def _maybe_build_heuristic_signal(candidate) -> Optional[Dict[str, Any]]:
            if not heuristic_enabled:
                return None
            from payhorizon.core.mining.generated_source_check import suggest_source_checks
            checks = suggest_source_checks(
                repo=repo,
                candidate_commit=candidate.commit_hash,
                parent_commit=candidate.parent_hash,
                changed_files=candidate.changed_files,
                source_extensions=heuristic_extensions,
                max_markers_per_file=heuristic_max_markers,
                max_files=heuristic_max_files,
            )
            if not checks:
                return None
            return {
                "name": f"generated_source_check_{candidate.commit_hash[:12]}",
                "kind": "generated_source_check",
                "source_checks": checks,
                # `command` populated for cache-key stability and human
                # readability in the JSONL row; not actually executed.
                "command": f"git-blob-marker-check ({len(checks)} files)",
                # Carry the source files for the dataset row -- the test_files
                # field is repurposed as "files this signal looks at."
                "test_files": [c["path"] for c in checks],
            }

        # Per-candidate signal builder. The CLI cares about test-selector
        # logic; the pipeline only sees the resolved signal dict.
        def signal_for(candidate):
            heuristic = _maybe_build_heuristic_signal(candidate)
            if heuristic is not None:
                return heuristic
            if test_selector is None:
                return {"name": signal_name} if signal_name else None
            test_files = test_selector.select_tests(candidate.changed_files)
            if not test_files:
                return None
            if companion_tests_rules:
                files_at_fix = repo.list_files_at(candidate.commit_hash)
                test_files = resolve_companion_tests(
                    test_files,
                    rules=companion_tests_rules,
                    files_at_fix=files_at_fix,
                )
                if not test_files:
                    return None
            try:
                formatted_cmd = build_changed_tests_signal_command(
                    test_files,
                    command_template=test_command_template,
                    command_by_glob=command_by_glob,
                )
            except ValueError as exc:
                # Surface as a synthetic skip via the pipeline.
                return {
                    "name": "changed_tests",
                    "command": "",
                    "test_files": test_files,
                    "_skip_reason": f"BAD_TEST_SELECTOR ({exc})",
                }
            return {
                "name": "changed_tests",
                "command": formatted_cmd,
                "test_files": test_files,
            }

        def _depth_for_signal(signal: Any) -> int:
            """Pick the right depth for the signal kind.

            Test signals are bounded by the runtime container's Ruby
            compatibility window (max_back_steps from `search:`). Heuristic
            blob-marker signals don't run code at all -- they're cheap
            enough to walk much deeper, and are the only path that can
            reach historical commits the test runtime can't reproduce.
            """
            if isinstance(signal, dict) and (
                signal.get("kind") == "generated_source_check"
                or signal.get("type") == "generated_source_check"
                or (isinstance(signal.get("source_checks"), list) and signal["source_checks"])
            ):
                return heuristic_max_back_steps
            return max_back_steps

        def triage_fn(candidate, signal):
            if signal.get("_skip_reason"):
                from payhorizon.core.base.models import RegressionResult as _RR
                return _RR(
                    fixing_commit=candidate.commit_hash,
                    inducing_commit=None,
                    working_commit=None,
                    signal_name="changed_tests",
                    status=f"SKIPPED_{signal['_skip_reason']}",
                    evidence={"candidate_message": candidate.message,
                              "changed_files": candidate.changed_files},
                    fix_parent_commit=candidate.parent_hash,
                )
            return search.localize_regression(
                candidate,
                signal if test_selector else signal_name,
                max_back_steps=_depth_for_signal(signal),
                triage_only=True,
            )

        def deep_fn(candidate, signal):
            if signal.get("_skip_reason"):
                from payhorizon.core.base.models import RegressionResult as _RR
                return _RR(
                    fixing_commit=candidate.commit_hash,
                    inducing_commit=None,
                    working_commit=None,
                    signal_name="changed_tests",
                    status=f"SKIPPED_{signal['_skip_reason']}",
                    evidence={"candidate_message": candidate.message,
                              "changed_files": candidate.changed_files},
                    fix_parent_commit=candidate.parent_hash,
                )
            return search.localize_regression(
                candidate,
                signal if test_selector else signal_name,
                max_back_steps=_depth_for_signal(signal),
                triage_only=False,
            )

        # Print one line per pipeline event so users see progress live --
        # crucial when triage_workers > 1 because submission order != completion.
        # We *also* write each completed result to JSONL incrementally, instead
        # of buffering until the whole pipeline finishes. Two reasons:
        #   - long scans (12 candidates x 8min = 90+min on Mastodon) shouldn't
        #     leave the user with an empty JSONL until the very end -- if a
        #     run is interrupted (Ctrl-C, OOM, network blip on git ops) we
        #     want every completed candidate already on disk.
        #   - users can `python scripts/peek/peek_row.py` mid-scan to inspect the
        #     evidence for the candidates that have already finished.
        events_lock = threading.Lock()
        # IDs we've already streamed, keyed by event id, so the post-loop
        # write_all only handles results that somehow bypassed `emit`
        # (defensive; current pipeline emits for every completed candidate).
        streamed: set[int] = set()

        def _stitch_scan_telemetry(result) -> None:
            result.evidence.setdefault("telemetry", {})
            tm = result.evidence["telemetry"]
            tm.setdefault("scan", {})
            scan_meta = {
                "run_id": scan_id,
                "resume": resume,
                "utc_started": scan_started,
                "rails_prewarm": prewarm_summary,
                "pipeline": {
                    "mode": pipeline_cfg.pipeline,
                    "triage_workers": pipeline_cfg.triage_workers,
                    "deep_workers": pipeline_cfg.deep_workers,
                },
            }
            if pin_meta is not None:
                scan_meta["pin"] = dict(pin_meta)
            if eval_cache is not None:
                scan_meta["evaluation_cache"] = {
                    "path": str(eval_cache.path) if eval_cache.path else None,
                    "stats": eval_cache.stats,
                }
            tm["scan"].update(scan_meta)

        def emit(event: PipelineEvent) -> None:
            if event.stage != "completed":
                return
            with events_lock:
                summary = ""
                if event.result is not None:
                    sig = event.result.evidence.get("signal") or {}
                    files = sig.get("test_files") or []
                    if len(files) == 1:
                        summary = f" ({files[0]})"
                    elif files:
                        summary = f" ({len(files)} test files)"
                print(
                    f"[{event.phase} {event.index}/{event.total}] "
                    f"{event.candidate.commit_hash[:8]} -> "
                    f"{event.result.status if event.result else '???'}{summary} "
                    f"({event.duration_seconds:.1f}s)",
                    flush=True,
                )
                # Persist immediately. Skip if no result (e.g. exception event
                # before the deep fn ran).
                if event.result is not None:
                    _stitch_scan_telemetry(event.result)
                    writer.write(event.result)
                    streamed.add(id(event.result))

        pipeline = CandidatePipeline(
            pipeline_cfg,
            triage_fn=triage_fn,
            deep_fn=deep_fn,
            signal_for=signal_for,
            emit=emit,
        )
        all_results = pipeline.run(candidates)

        # Defensive: cover any results the emit callback didn't stream.
        for result in all_results:
            if id(result) in streamed:
                continue
            _stitch_scan_telemetry(result)
            writer.write(result)

        print(f"Done. Results written to: {output_path}", flush=True)
        return 0

    finally:
        drop_scan_lock(lock_path)
        restore_repository_head(repo, original_ref, branch)



