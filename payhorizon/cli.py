import argparse
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from payhorizon.adapters.registry import get_adapter
from payhorizon.core.mining.candidate_detector import CandidateFixDetector
from payhorizon.core.dataset.dataset_writer import DatasetWriter
from payhorizon.core.dataset.dataset_catalog import merge_jsonl_files, summarize_dataset, validate_dataset_file
from payhorizon.core.diagnostics.doctor import diagnose, render_report
from payhorizon.core.runner.environment_runner import (
    DockerRunner,
    EnvironmentRunner,
    LocalRunner,
)
from payhorizon.core.mining.evaluation_cache import EvaluationCache
from payhorizon.core.vcs.git_repository import GitRepository
from payhorizon.core.config.profile import ProfileError, load_profile
from payhorizon.core.config.projects_list import load_projects_list
from payhorizon.core.vcs.pinned_candidate import (
    candidate_fix_from_oid,
    ensure_pr_merge_commit_local,
    github_repo_from_profile,
    parse_github_repo_arg,
    resolve_pr_to_merge_oid,
    resolve_ref_to_commit_oid,
    warn_if_not_branch_ancestor,
)
from payhorizon.core.mining.regression_search import RegressionSearch
from payhorizon.core.mining.scan_pipeline import (
    CandidatePipeline,
    PipelineConfig,
    PipelineEvent,
)
from payhorizon.core.runner.docker_daemon import DockerUnavailableError
from payhorizon.core.lifecycle.scan_lock import (
    ScanLockError,
    concurrent_scans_allowed,
    drop_scan_lock,
    take_scan_lock,
)
from payhorizon.core.lifecycle.runtime_lifecycle import (
    LifecycleError,
    resolve as resolve_lifecycle,
    run_compose,
    runtime_container_running,
)
from payhorizon.core.lifecycle.secret_seeder import (
    seed_secrets_in_env_file,
    summarize_seed_actions,
)
from payhorizon.core.mining.test_selector import (
    TestSelector,
    build_changed_tests_signal_command,
    resolve_companion_tests,
)


def _restore_repository_head(repo: GitRepository, original_ref: str, branch: str) -> None:
    """Return the clone to where the scan started.

    ``localize_regression`` uses forced checkouts; restore tries normally first
    (preserving stray edits when possible), then forces, then the profile branch.
    """

    try:
        repo.checkout(original_ref)
        return
    except subprocess.CalledProcessError:
        pass
    try:
        repo.checkout(original_ref, force=True)
        return
    except subprocess.CalledProcessError:
        repo.restore_branch(branch, force=True)


def _build_runner(profile: Dict[str, Any]) -> EnvironmentRunner:
    """Construct the runtime runner declared by `runtime.type` in the profile."""
    runtime_config = profile.get("runtime") or {}
    runner_type = runtime_config.get("type", "local")

    if runner_type == "local":
        return LocalRunner(profile)
    if runner_type == "docker":
        return DockerRunner(profile)

    raise ValueError(
        f"Unsupported runtime type: {runner_type!r}. "
        f"Known types: ['local', 'docker']."
    )


def _prewarm_rails(
    *,
    runner: EnvironmentRunner,
    repo: GitRepository,
    adapter: Any,
    profile: Dict[str, Any],
    fix_commit: str,
) -> Dict[str, Any]:
    """Pre-load Rails + RSpec once before the localization loop.

    Payhorizon optimization #3a. The first ``bundle exec rspec ...`` of any
    scan pays the full Rails cold boot (~60-90s on Mastodon) inside the
    regression-search probe, which inflates per-probe telemetry and conflates
    "startup" with "spec time." Pre-warming at the *fix commit* (which the
    search will check out anyway as its first action) moves that cold cost
    into a clearly labelled prologue. Bootsnap's compiled-iseq + autoload-path
    caches (mounted on the named ``bootsnap_cache`` volume) survive into the
    per-candidate probes that follow, so probe[0] sees a warm Rails too.

    Opt-in via profile: ``runtime.prewarm_rails: true``. Returns a small dict
    that callers stitch into the run-level telemetry.
    """
    runtime_cfg = profile.get("runtime") or {}
    if not runtime_cfg.get("prewarm_rails"):
        return {"enabled": False}

    repo.checkout(fix_commit, force=True)
    adapter.recovery_prepare(repo.repo_path, profile)

    print("  Rails pre-warm: booting Rails once via `bundle exec rspec --version`...")
    t0 = time.perf_counter()
    completed = runner.run("bundle exec rspec --version", repo.repo_path)
    elapsed = round(time.perf_counter() - t0, 2)
    ok = completed.returncode == 0
    summary: Dict[str, Any] = {
        "enabled": True,
        "fix_commit": fix_commit,
        "exit_code": completed.returncode,
        "duration_seconds": elapsed,
        "succeeded": ok,
    }
    print(f"  Rails pre-warm: {elapsed}s (exit={completed.returncode})")
    if not ok:
        tail = (completed.stderr or "").strip().splitlines()[-5:]
        for line in tail:
            print(f"    rspec stderr> {line}")
    return summary


def _ensure_runtime_up(profile: Dict[str, Any], profile_path: str) -> None:
    """Make sure the docker runtime container is running before scan begins.

    Without this, an absent container (Docker Desktop restart, manual ``down``,
    WSL shutdown on Windows...) causes every probe to fail identically with
    ``No such container`` in milliseconds, burning candidates against a dead
    runtime. This helper is the scan-time analogue of running ``payhorizon
    up`` first.

    No-op for non-docker runtimes and for already-running containers. When the
    container is missing or stopped, it shells out to the same compose-up code
    path used by ``cli.up`` (idempotent: ``docker compose up -d`` starts stopped
    containers, recreates missing ones, and skips work when nothing changed).

    Auto-generates any test-only secrets the profile flags BEFORE compose runs,
    mirroring ``cli.up`` so ``${VAR:?}`` substitution succeeds on a fresh stack.
    """
    runtime_cfg = profile.get("runtime") or {}
    if runtime_cfg.get("type") != "docker":
        return

    container = runtime_cfg.get("container")
    if not container:
        return  # DockerRunner will raise its own error.

    if runtime_container_running(container):
        return

    print(
        f"Runtime container {container!r} not running; bringing the stack up..."
    )
    profile_path_obj = Path(profile_path).expanduser().resolve()
    try:
        resolved = resolve_lifecycle(profile, profile_path_obj)
    except LifecycleError as exc:
        raise RuntimeError(
            f"Cannot auto-start runtime: {exc}"
        ) from exc

    secret_specs = runtime_cfg.get("auto_generate_secrets")
    if secret_specs:
        seed_actions = seed_secrets_in_env_file(resolved.env_file, secret_specs)
        summary = summarize_seed_actions(seed_actions)
        if summary:
            print(summary)

    overrides: Dict[str, str] = {}
    proj = profile.get("project") or {}
    rp = proj.get("repo_path")
    if isinstance(rp, str) and rp.strip():
        overrides["PROJECT_REPO_PATH"] = rp

    rc = run_compose(resolved, ["up", "-d"], env_overrides=overrides or None)
    if rc != 0:
        raise RuntimeError(
            f"`docker compose up -d` failed with exit code {rc}. "
            "Run `payhorizon up --profile <profile>` manually for full output."
        )

    if not runtime_container_running(container):
        raise RuntimeError(
            f"Compose returned 0 but container {container!r} is still not "
            "running. Check `docker compose logs` for the runtime service."
        )


def _build_evaluation_cache(
    profile: Dict[str, Any],
    output_path: str,
) -> Optional[EvaluationCache]:
    """Construct (or skip) the persistent probe-result cache for this scan.

    Defaults to ON, persisted next to the JSONL output as ``<output_dir>/
    cache/eval.json``. Disable with ``runtime.evaluation_cache.enabled: false``
    when comparing two profile changes that should be treated as separate
    runs. Profiles can also pin a path explicitly so multiple profiles can
    share a cache (useful when the only difference is e.g. ``max_back_steps``
    -- the probe results are byte-identical and re-using them is fine).
    """
    runtime_cfg = profile.get("runtime") or {}
    cache_cfg = runtime_cfg.get("evaluation_cache") or {}
    if cache_cfg.get("enabled") is False:
        return None
    explicit = cache_cfg.get("path")
    if explicit:
        cache_path = Path(explicit).expanduser()
    else:
        out_path = Path(output_path).expanduser()
        cache_path = out_path.parent / "cache" / "eval.json"
    try:
        return EvaluationCache(cache_path, autosave=True)
    except OSError as exc:
        # Disk failure shouldn't kill the scan; log and proceed cache-less.
        print(f"WARNING: evaluation cache unavailable ({exc}); running without cache.")
        return None


def _build_git_runner(profile: Dict[str, Any]) -> EnvironmentRunner:
    """Runner for git history mutation.

    Docker profiles bind-mount the host checkout into the runtime container.
    Checkouts against a Windows-mounted `.git` from
    Linux git are fragile (index.lock / filesystem semantics). Use host git for
    checkout/diff/rev-list and keep Docker for project commands.
    """
    runtime_config = profile.get("runtime") or {}
    if runtime_config.get("type") == "docker":
        return LocalRunner(profile)
    return _build_runner(profile)


def doctor(profile_path: str) -> int:
    """Pre-flight diagnosis: validate repo, runtime, and declared probes."""
    profile = load_profile(profile_path)
    # Match ``scan``: docker profiles need the compose stack up before any
    # ``docker exec`` probe. ``ensure_docker_ready`` (inside compose / runner)
    # only waits for the daemon, not the runtime container.
    try:
        _ensure_runtime_up(profile, profile_path)
    except (DockerUnavailableError, RuntimeError) as exc:
        print(f"Error: {exc}")
        return 2
    runner = _build_runner(profile)
    report = diagnose(profile, runner)
    print(render_report(report))
    return 0 if report.healthy else 1


def clone(profile_path: str) -> int:
    """Clone the upstream target repo declared in the profile.

    Thin convenience: runs ``git clone`` from ``workspace.upstream`` into the
    profile's resolved ``repo_path``. You own checkout layout and credentials;
    Payhorizon only reads the profile.
    """
    profile = load_profile(profile_path)
    project = profile.get("project") or {}
    workspace = profile.get("workspace") or {}

    upstream = workspace.get("upstream") or project.get("upstream")
    target = Path(str(project.get("repo_path", ""))).expanduser()

    if not upstream:
        print(
            "Error: profile has no `workspace.upstream` (or `project.upstream`) URL "
            "to clone from. Either add one, or `git clone` the repo manually into "
            f"{target}."
        )
        return 1

    if not str(target):
        print("Error: profile has no `project.repo_path` to clone into.")
        return 1

    if target.exists():
        print(f"Already present: {target}")
        print("(Skipping clone. Delete the directory or `git fetch` manually if you want to refresh.)")
        return 0

    target.parent.mkdir(parents=True, exist_ok=True)
    print(f"Cloning {upstream} -> {target}")
    completed = subprocess.run(
        ["git", "clone", upstream, str(target)],
        check=False,
    )
    return completed.returncode


def batch_scan(
    list_path: str,
    *,
    skip_doctor: bool = False,
    resume: bool = False,
    fail_fast: bool = False,
) -> int:
    """Run ``scan`` for each profile path in a ``--profiles-list`` file."""
    paths = load_projects_list(Path(list_path))
    if not paths:
        print(f"Error: no profile entries in {list_path!r} (blank or comment-only?).")
        return 1

    worst = 0
    total = len(paths)
    for i, profile_path in enumerate(paths, start=1):
        print(f"\n=== batch scan [{i}/{total}]: {profile_path} ===\n")
        rc = scan(profile_path, skip_doctor=skip_doctor, resume=resume)
        if rc != 0:
            worst = max(worst, rc)
            if fail_fast:
                return rc
    return worst


def batch_clone(list_path: str) -> int:
    """Clone upstream for each profile in a list file (``clone`` semantics per entry)."""
    paths = load_projects_list(Path(list_path))
    if not paths:
        print(f"Error: no profile entries in {list_path!r} (blank or comment-only?).")
        return 1

    worst = 0
    total = len(paths)
    for i, profile_path in enumerate(paths, start=1):
        print(f"\n=== batch clone [{i}/{total}]: {profile_path} ===\n")
        worst = max(worst, clone(profile_path))
    return worst


def up(profile_path: str, build: bool = True) -> int:
    """Bring up the docker compose stack declared by a profile.

    Reads `runtime.framework` from the profile, finds the matching template
    under `runtimes/<framework>/`, finds the per-profile env file by
    convention (`<profile_path>.env`), and shells out to `docker compose
    up -d [--build]`.

    Errors clearly when the profile is the wrong runtime type, when the
    framework field is missing, or when the env file is absent.
    """
    profile_path_obj = Path(profile_path).expanduser().resolve()
    profile = load_profile(profile_path)
    try:
        resolved = resolve_lifecycle(profile, profile_path_obj)
    except LifecycleError as exc:
        print(f"Error: {exc}")
        return 1

    # Auto-generate any test-only secrets the profile flags
    # (``runtime.auto_generate_secrets``). Done before compose runs so the
    # values are present when ``${VAR:?}`` substitution happens.
    runtime_cfg = profile.get("runtime") or {}
    secret_specs = runtime_cfg.get("auto_generate_secrets")
    if secret_specs:
        seed_actions = seed_secrets_in_env_file(resolved.env_file, secret_specs)
        summary = summarize_seed_actions(seed_actions)
        if summary:
            print(summary)

    print(
        f"Bringing up '{resolved.framework}' stack for "
        f"profile {profile_path_obj.name}..."
    )
    extra: list[str] = ["up", "-d"]
    if build:
        extra.append("--build")

    overrides: Dict[str, str] = {}
    proj = profile.get("project") or {}
    rp = proj.get("repo_path")
    if isinstance(rp, str) and rp.strip():
        overrides["PROJECT_REPO_PATH"] = rp

    return run_compose(resolved, extra, env_overrides=overrides or None)


def down(profile_path: str, volumes: bool = False) -> int:
    """Stop the docker compose stack declared by a profile.

    By default, named volumes (gem cache, Postgres data) are preserved so
    the next `up` is fast. Pass `volumes=True` to nuke them.
    """
    profile_path_obj = Path(profile_path).expanduser().resolve()
    profile = load_profile(profile_path)
    try:
        resolved = resolve_lifecycle(profile, profile_path_obj)
    except LifecycleError as exc:
        print(f"Error: {exc}")
        return 1

    extra: list[str] = ["down"]
    if volumes:
        extra.append("-v")

    overrides: Dict[str, str] = {}
    proj = profile.get("project") or {}
    rp = proj.get("repo_path")
    if isinstance(rp, str) and rp.strip():
        overrides["PROJECT_REPO_PATH"] = rp

    return run_compose(resolved, extra, env_overrides=overrides or None)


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
        _ensure_runtime_up(profile, profile_path)
    except (DockerUnavailableError, RuntimeError) as exc:
        print(f"Error: {exc}")
        return 2

    runner = _build_runner(profile)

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
    git_runner = _build_git_runner(profile)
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
        eval_cache = _build_evaluation_cache(profile, output_path)

        search = RegressionSearch(repo, adapter, profile, evaluation_cache=eval_cache)

        print(f"Repository: {repo.repo_path}")
        print(f"Branch/ref: {branch}")
        print(f"Adapter: {adapter.name()}")
        print(f"Signal: {signal_name or 'changed-tests'}")
        print(f"Candidates found: {len(candidates)}")

        prewarm_summary: Dict[str, Any] = {"enabled": False}
        if candidates:
            prewarm_summary = _prewarm_rails(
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
        events_lock = __import__("threading").Lock()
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
        _restore_repository_head(repo, original_ref, branch)




def dataset_validate_cli(jsonl_path: str, max_messages: int) -> int:
    ok, bad, msgs = validate_dataset_file(jsonl_path)
    shown = msgs[:max_messages]
    for m in shown:
        print(m)
    print(f"valid_lines={ok} invalid_lines={bad}")
    if bad or any("no such file" in m for m in msgs):
        return 1
    return 0


def dataset_summarize_cli(jsonl_path: str) -> int:
    path = Path(jsonl_path).expanduser()
    if not path.is_file():
        print(f"no such file: {path}")
        return 1
    try:
        n, counts = summarize_dataset(str(path))
    except ValueError as exc:
        print(exc)
        return 1
    print(f"rows={n}")
    for label, ct in counts.most_common():
        print(f"  {label}: {ct}")
    return 0


def dataset_merge_cli(dest: str, inputs: list[str], truncate: bool) -> int:
    out = Path(dest)
    n = merge_jsonl_files(out, [Path(i) for i in inputs], truncate=truncate)
    print(f"wrote {n} non-empty lines -> {out.expanduser().resolve()}")
    return 0

def main() -> None:
    parser = argparse.ArgumentParser(prog="payhorizon")
    subparsers = parser.add_subparsers(dest="command", required=True)

    scan_parser = subparsers.add_parser(
        "scan",
        help="Mine regressions for a profile (runs doctor pre-flight by default).",
    )
    scan_parser.add_argument(
        "--profile",
        metavar="YAML",
        default=None,
        help="Single YAML profile path.",
    )
    scan_parser.add_argument(
        "--profiles-list",
        default=None,
        metavar="PATH",
        help=(
            "Text file with one profile path per line (batch); "
            "relative paths resolve under that file's directory."
        ),
    )
    scan_parser.add_argument(
        "--resume",
        action="store_true",
        help="Append to profile output JSONL instead of truncating it first.",
    )
    scan_parser.add_argument(
        "--skip-doctor",
        action="store_true",
        help="Bypass doctor pre-flight (single profile or batch).",
    )
    scan_parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="Only with --profiles-list: stop after first non-zero scan exit.",
    )
    pin_group = scan_parser.add_mutually_exclusive_group()
    pin_group.add_argument(
        "--candidate-commit",
        default=None,
        metavar="SHA",
        help=(
            "Analyze only this fixing commit (same output schema as scanning many "
            "candidates; skips candidate_detection enumeration)."
        ),
    )
    pin_group.add_argument(
        "--candidate-pr",
        default=None,
        type=int,
        metavar="N",
        help=(
            "GitHub PR number: resolve the merged commit and analyze it only. "
            "Requires workspace.upstream on github.com or --github-repo OWNER/REPO."
        ),
    )
    scan_parser.add_argument(
        "--github-repo",
        default=None,
        metavar="OWNER/REPO",
        help="With --candidate-pr: GitHub repository (default: parse workspace.upstream).",
    )
    scan_parser.add_argument(
        "--pull-remote",
        default="origin",
        metavar="NAME",
        help="With --candidate-pr: git remote for refs/pull/N/merge (default: origin).",
    )

    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Diagnose a profile: repo exists, runtime works, probes pass.",
    )
    doctor_parser.add_argument("--profile", required=True)

    clone_parser = subparsers.add_parser(
        "clone",
        help="Clone the profile's upstream repo into its repo_path.",
    )
    clone_parser.add_argument("--profile", metavar="YAML", default=None)
    clone_parser.add_argument(
        "--profiles-list",
        default=None,
        metavar="PATH",
        help="Clone for every profile path listed in this file (same format as scan).",
    )

    up_parser = subparsers.add_parser(
        "up",
        help=(
            "Bring up the docker compose stack declared by a profile "
            "(runtime.type must be docker)."
        ),
    )
    up_parser.add_argument("--profile", required=True)
    up_parser.add_argument(
        "--no-build",
        action="store_true",
        help="Skip the build step (use the cached image as-is).",
    )

    down_parser = subparsers.add_parser(
        "down",
        help=(
            "Stop the docker compose stack declared by a profile. "
            "Named volumes are preserved unless --volumes is passed."
        ),
    )
    down_parser.add_argument("--profile", required=True)
    down_parser.add_argument(
        "--volumes",
        "-v",
        action="store_true",
        help="Also remove named volumes (gem cache, Postgres data).",
    )

    ds_parser = subparsers.add_parser(
        "dataset",
        help="Validate, summarize, or merge regression JSONL outputs.",
    )
    ds_sub = ds_parser.add_subparsers(dest="dataset_cmd", required=True)

    ds_validate = ds_sub.add_parser("validate", help="Check regression JSON rows.")
    ds_validate.add_argument("--jsonl", required=True)
    ds_validate.add_argument("--max-messages", type=int, default=25)

    ds_summarize = ds_sub.add_parser("summarize", help="Count rows by status field.")
    ds_summarize.add_argument("--jsonl", required=True)

    ds_merge = ds_sub.add_parser("merge", help="Concatenate JSONL files.")
    ds_merge.add_argument("--output", "-o", required=True)
    ds_merge.add_argument(
        "--truncate",
        action="store_true",
        help="Truncate the output file before appending merged lines.",
    )
    ds_merge.add_argument("inputs", nargs="+", metavar="INPUT")

    args = parser.parse_args()

    # Catch profile-loading errors here so user-facing problems (a missing
    # .env, a malformed YAML, a missing PROJECT_REPO_PATH) surface as clean
    # one-liners instead of Python tracebacks. Real bugs still escape.
    try:
        if args.command == "scan":
            if bool(args.profile) == bool(args.profiles_list):
                scan_parser.error("scan requires exactly one of --profile or --profiles-list")
            if args.fail_fast and not args.profiles_list:
                scan_parser.error("--fail-fast only applies with --profiles-list")
            if args.profiles_list:
                pin_args = [args.candidate_commit, args.candidate_pr]
                if any(x is not None for x in pin_args):
                    scan_parser.error(
                        "--candidate-commit / --candidate-pr require --profile "
                        "(not compatible with --profiles-list)."
                    )
                if getattr(args, "github_repo", None):
                    scan_parser.error("--github-repo requires --candidate-pr (--profile scan only).")
                sys.exit(
                    batch_scan(
                        args.profiles_list,
                        skip_doctor=args.skip_doctor,
                        resume=args.resume,
                        fail_fast=args.fail_fast,
                    )
                )
            if getattr(args, "github_repo", None) is not None and args.candidate_pr is None:
                scan_parser.error("--github-repo requires --candidate-pr")
            sys.exit(
                scan(
                    args.profile,
                    skip_doctor=args.skip_doctor,
                    resume=args.resume,
                    candidate_commit=args.candidate_commit,
                    candidate_pr=args.candidate_pr,
                    github_repo=args.github_repo,
                    pull_remote=args.pull_remote,
                )
            )
        elif args.command == "doctor":
            sys.exit(doctor(args.profile))
        elif args.command == "clone":
            if bool(args.profile) == bool(args.profiles_list):
                clone_parser.error("clone requires exactly one of --profile or --profiles-list")
            if args.profiles_list:
                sys.exit(batch_clone(args.profiles_list))
            sys.exit(clone(args.profile))
        elif args.command == "up":
            sys.exit(up(args.profile, build=not args.no_build))
        elif args.command == "down":
            sys.exit(down(args.profile, volumes=args.volumes))
        elif args.command == "dataset":
            cmd = getattr(args, "dataset_cmd", None)
            if cmd == "validate":
                sys.exit(
                    dataset_validate_cli(args.jsonl, args.max_messages)
                )
            if cmd == "summarize":
                sys.exit(dataset_summarize_cli(args.jsonl))
            if cmd == "merge":
                sys.exit(
                    dataset_merge_cli(args.output, list(args.inputs), args.truncate)
                )
            raise RuntimeError("unhandled dataset subcommand")
    except DockerUnavailableError as exc:
        print(f"Error: {exc}")
        sys.exit(1)
    except ProfileError as exc:
        print(f"Error: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
