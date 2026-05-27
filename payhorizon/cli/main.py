"""Argparse wiring and dispatcher for ``payhorizon``."""

from __future__ import annotations

import argparse
import sys

from payhorizon.core.config.profile import ProfileError
from payhorizon.core.runner.docker_daemon import DockerUnavailableError

from payhorizon.cli.commands.batch import batch_clone, batch_scan
from payhorizon.cli.commands.clone import clone
from payhorizon.cli.commands.dataset_cmd import (
    dataset_merge_cli,
    dataset_summarize_cli,
    dataset_validate_cli,
)
from payhorizon.cli.commands.doctor import doctor
from payhorizon.cli.commands.lifecycle import down, up
from payhorizon.cli.commands.scan import scan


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
