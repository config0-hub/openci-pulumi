"""Installed entry point for running a job or interpreting a downloaded engine result."""

import argparse
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

from botocore.exceptions import ClientError

from .results import MARKER, OUTCOMES, Failure, collect, require
from .runner import run


def target(args):
    backend = urlsplit(args.backend)
    require(
        (args.backend.startswith("s3://") and backend.hostname and backend.username is None)
        or (args.backend.startswith("file:///") and not backend.netloc and backend.path.startswith("/")),
        "Use a tenant S3 URL or absolute file:// fixture",
    )
    require(
        re.fullmatch("[0-9]{12}", args.account)
        and re.fullmatch("[a-z0-9-]+", args.region)
        and re.fullmatch("[A-Za-z0-9_][A-Za-z0-9_-]*", args.stack)
        and len("openci-pulumi-" + args.stack) <= 80,
        "Expected account ID, region and an SQS-compatible stack name",
    )
    return dict(
        operation=args.operation,
        stack=args.stack,
        queue=f"openci-pulumi-{args.stack}",
        backend=args.backend,
        project="openci-sqs",
        account=args.account,
        region=args.region,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(prog="openci-pulumi")
    commands = parser.add_subparsers(dest="command", required=True)
    console = commands.add_parser("console", help="Browse the hosted registry on loopback")
    console.add_argument("--port", type=int, default=8765)
    job = commands.add_parser("run", help="Execute one native operation")
    job.add_argument("--project-dir", required=True, type=Path)
    job.add_argument("--secrets-provider", help="For init only, awskms://... or passphrase for file://")
    read = commands.add_parser("collect", help="Check a downloaded CodeBuild xe_result.json")
    read.add_argument("--result", type=Path, required=True)
    read.add_argument("--trigger-id", required=True)
    job.add_argument("operation", choices=OUTCOMES)
    read.add_argument("operation", choices=[op for op in OUTCOMES if op != "init"])
    for command in (job, read):
        for name in ("account", "region", "stack", "backend"):
            command.add_argument("--" + name, required=True)
    args = parser.parse_args(argv)
    if args.command == "console":
        from .console import serve

        return serve(args.port)
    try:
        expected = target(args)
        if args.command == "collect":
            require(args.result.is_file(), "No terminal engine result file")
            result = collect(json.loads(args.result.read_text()), expected, args.trigger_id)
        else:
            result = run(expected, args.project_dir, args.secrets_provider)
            if args.operation == "destroy":
                print(f"CONFIG0_DESTROY_PRE_STATE_COUNT={result['pre_count']}")
                print(f"CONFIG0_DESTROY_POST_STATE_COUNT={result['post_count']}")
        print(MARKER + json.dumps(result, sort_keys=True))
        return 0
    except Exception as exc:
        # Do not repeat subprocess stderr, state, credentials, or arbitrary AWS error messages.
        reason = str(exc) if isinstance(exc, Failure) else type(exc).__name__
        if isinstance(exc, ClientError) and exc.response.get("Error", {}).get("Code") in (
            "AccessDenied",
            "AccessDeniedException",
        ):
            reason = "access denied"
        print(
            f"{args.operation} {args.stack} failed: {reason}. Inspect state and AWS before retrying.",
            file=sys.stderr,
        )
        return 1
