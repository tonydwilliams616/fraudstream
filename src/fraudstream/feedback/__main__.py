"""python -m fraudstream.feedback build - a labelled training set from one live session.

What: reads one real date of the scored archive (one live session), joins it
      with the chargeback feed under the point-in-time and maturity rules
      (builder.py), takes the cards and shops from the reference dataset the
      apps ran on, and publishes the result as an immutable dataset version
      live/vN in the datasets bucket - the same files and checks as a generated
      version (Parquet tables + manifest with fingerprints), plus build.json:
      the report of what was kept, dropped and labelled, and why.
Usage:
  python -m fraudstream.feedback build --date 2026-11-28 --version v1 [--dry-run]
      [--cutoff 2026-12-03T10:00:00+00:00] [--maturity-days 3]
      [--reference s3://fs-datasets-<acct>/transactions/v2]
      [--scored-bucket ...] [--datasets-bucket ...]
  --dry-run prints the report and publishes nothing.
Needs AWS credentials (read the scored bucket, read + write the datasets bucket).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import date
from pathlib import Path

import pandas as pd

from fraudstream.feedback.builder import (
    MATURITY_DAYS,
    label_session,
    read_chargebacks,
    read_session,
    to_dataset,
)
from fraudstream.storage import MANIFEST, download_version, load_version, save_version, upload_files

ACCOUNT = "831547420318"
BUILD_REPORT = "build.json"
NAME = "live"  # live/v1, live/v2, ... next to the generated transactions/vN


def build(args, s3) -> dict:
    transactions, duplicates = read_session(s3, args.scored_bucket, date.fromisoformat(args.date))
    chargebacks = read_chargebacks(s3, args.scored_bucket)
    cutoff = pd.Timestamp(args.cutoff) if args.cutoff else None
    labelled, report = label_session(transactions, chargebacks, cutoff, args.maturity_days)
    report = {
        "session_date": args.date,
        "duplicates_dropped": duplicates,
        **report,
        "reference_dataset": args.reference,
    }
    if args.dry_run:
        return report

    with tempfile.TemporaryDirectory() as tmp:
        reference, _ = load_version(download_version(args.reference, Path(tmp) / "reference", s3))
        manifest = save_version(
            to_dataset(labelled, reference), Path(tmp) / "out", args.version, NAME
        )
        folder = Path(tmp) / "out" / NAME / args.version
        (folder / BUILD_REPORT).write_text(json.dumps(report, indent=2) + "\n")
        files = [t["file"] for t in manifest["tables"].values()] + [BUILD_REPORT, MANIFEST]
        upload_files(folder, files, args.datasets_bucket, manifest["dataset"], s3)  # manifest last
    report["published"] = f"s3://{args.datasets_bucket}/{NAME}/{args.version}/"
    return report


def main(argv: list[str] | None = None, s3=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m fraudstream.feedback")
    commands = parser.add_subparsers(dest="command", required=True)
    b = commands.add_parser("build", help="labelled training set from one live session")
    b.add_argument("--date", required=True, help="the session's real date, e.g. 2026-11-28")
    b.add_argument(
        "--version", required=True, help="new dataset version, e.g. v1 (never overwritten)"
    )
    b.add_argument("--cutoff", help="build as of this simulated time (default: the session's end)")
    b.add_argument("--maturity-days", type=float, default=MATURITY_DAYS)
    b.add_argument(
        "--reference",
        default=os.environ.get("REFERENCE_DATASET", f"s3://fs-datasets-{ACCOUNT}/transactions/v2"),
        help="dataset version whose cards and shops the session used",
    )
    b.add_argument(
        "--scored-bucket", default=os.environ.get("SCORED_BUCKET", f"fs-scored-{ACCOUNT}")
    )
    b.add_argument(
        "--datasets-bucket", default=os.environ.get("DATASETS_BUCKET", f"fs-datasets-{ACCOUNT}")
    )
    b.add_argument("--dry-run", action="store_true", help="print the report, publish nothing")
    args = parser.parse_args(argv)

    if s3 is None:
        import boto3

        s3 = boto3.client("s3")
    print(json.dumps(build(args, s3), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
