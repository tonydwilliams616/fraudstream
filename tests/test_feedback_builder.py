"""Tests for fraudstream.feedback - the labelled training set from a live session.

What: a session is read once per transaction, in event-time order; the
      chargeback feed keeps the earliest letter per transaction; only letters
      known by the cut-off label fraud (later ones are counted, not used);
      transactions younger than the maturity window are dropped; unreported
      fraud stays "legit" (label noise); a session too short to label is
      refused; the result has exactly a generated dataset's columns and the
      pipeline's time split accepts it; --dry-run reports without publishing.
Why:  a mistake here doesn't crash anything - it quietly teaches the next model
      from the future (leakage) or from unfinished answers. Fakes stand in for
      S3, so no AWS is needed.
"""

import gzip
import io
import json

import pandas as pd
import pytest

from fraudstream.feedback.__main__ import main
from fraudstream.feedback.builder import (
    COLUMNS,
    LIVE_FRAUD_TYPE,
    label_session,
    read_chargebacks,
    read_session,
    to_dataset,
)
from fraudstream.generator.dataset import DatasetParams, generate_dataset
from fraudstream.training.data import time_split

T0 = pd.Timestamp("2026-11-28T00:00:00Z")


class FakeS3:
    def __init__(self):
        self.objects = {}

    def put(self, bucket, key, body: bytes):
        self.objects[(bucket, key)] = body

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None, MaxKeys=None):
        keys = sorted(k for b, k in self.objects if b == Bucket and k.startswith(Prefix))
        return {"Contents": [{"Key": k} for k in keys], "IsTruncated": False}

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}


def record(n, hours, amount=10.0):
    """An archived record: raw fields plus what the consumer added (ignored here)."""
    return {
        "transaction_id": f"T{n}",
        "timestamp": (T0 + pd.Timedelta(hours=hours)).isoformat(),
        "card_id": "C1",
        "merchant_id": "M1",
        "merchant_category": "grocery",
        "channel": "in_person",
        "merchant_lat": 51.5,
        "merchant_lon": None,
        "amount": amount,
        "features": {"amount": amount},
        "score": 0.1,
        "model_version": 2,
    }


def letter(n, event_hours, known_hours):
    return {
        "transaction_id": f"T{n}",
        "card_id": "C1",
        "event_time": (T0 + pd.Timedelta(hours=event_hours)).isoformat(),
        "known_at": (T0 + pd.Timedelta(hours=known_hours)).isoformat(),
        "reason": "fraud",
    }


def session_s3(records, letters, day="2026-11-28"):
    s3 = FakeS3()
    half = len(records) // 2
    for i, part in enumerate((records[:half], records[half:])):
        body = "\n".join(json.dumps(r) for r in part) + "\n"
        s3.put("scored", f"scored/dt={day}/hour=1{i}/f{i}.jsonl.gz", gzip.compress(body.encode()))
    body = "\n".join(json.dumps(x) for x in letters) + "\n"
    s3.put("scored", "labels/chargebacks/dt=2026-11-30/a.jsonl", body.encode())
    s3.put("scored", "scored/dt=2026-11-29/hour=00/other-day.jsonl.gz", gzip.compress(b""))
    return s3


# One session: transactions every 6 simulated hours for 6 days (T0..T23, hours 0..138).
RECORDS = [record(n, 6 * n) for n in range(24)]


def test_a_session_is_read_once_per_transaction_in_event_time_order():
    shuffled = RECORDS[12:] + RECORDS[:12] + RECORDS[:3]  # out of order, 3 archived twice
    transactions, duplicates = read_session(session_s3(shuffled, []), "scored", T0.date())
    assert duplicates == 3 and len(transactions) == 24
    assert transactions["timestamp"].is_monotonic_increasing
    assert list(transactions.columns) == COLUMNS[:-2]  # raw fields only, no consumer extras


def test_the_feed_keeps_the_earliest_letter_per_transaction():
    letters = [letter(1, 6, 60), letter(1, 6, 40), letter(2, 12, 50)]
    chargebacks = read_chargebacks(session_s3(RECORDS, letters), "scored")
    assert len(chargebacks) == 2
    assert chargebacks.set_index("transaction_id").loc["T1", "known_at"] == T0 + pd.Timedelta(
        hours=40
    )


def labelled_session(letters, **kw):
    s3 = session_s3(RECORDS, letters)
    transactions, _ = read_session(s3, "scored", T0.date())
    return label_session(transactions, read_chargebacks(s3, "scored"), **kw)


def test_only_letters_known_by_the_cutoff_label_fraud():
    # cut-off defaults to the session's last transaction: hour 138.
    letters = [letter(1, 6, 30), letter(2, 12, 139)]  # T2's letter arrives one hour too late
    labelled, report = labelled_session(letters)
    fraud = labelled.set_index("transaction_id")["is_fraud"]
    assert fraud["T1"] == 1 and fraud["T2"] == 0
    assert report["chargebacks_after_cutoff_ignored"] == 1
    assert labelled.loc[labelled["is_fraud"] == 1, "fraud_type"].tolist() == [LIVE_FRAUD_TYPE]


def test_transactions_younger_than_the_maturity_window_are_dropped():
    labelled, report = labelled_session([], maturity_days=3)
    # cut-off hour 138, mature only up to hour 66: T0..T11 kept, T12..T23 dropped
    assert labelled["transaction_id"].tolist() == [f"T{n}" for n in range(12)]
    assert report["immature_dropped"] == 12 and report["rows_labelled"] == 12


def test_a_letter_for_an_immature_transaction_does_not_sneak_in():
    labelled, report = labelled_session([letter(20, 120, 130)])  # known, but T20 is too young
    assert "T20" not in set(labelled["transaction_id"]) and labelled["is_fraud"].sum() == 0
    assert report["chargebacks_known_for_immature_rows"] == 1


def test_unreported_fraud_matures_as_legit_label_noise():
    labelled, report = labelled_session([])  # T3 was fraud in truth, but no letter ever came
    assert labelled.set_index("transaction_id").loc["T3", "is_fraud"] == 0
    assert report["frauds_labelled"] == 0


def test_an_earlier_cutoff_moves_both_rules():
    cutoff = T0 + pd.Timedelta(hours=96)
    labelled, report = labelled_session([letter(1, 6, 100)], cutoff=cutoff)
    assert labelled["timestamp"].max() <= cutoff - pd.Timedelta(days=3)
    assert labelled["is_fraud"].sum() == 0 and report["chargebacks_after_cutoff_ignored"] == 1


def test_a_session_too_short_to_label_is_refused():
    s3 = session_s3(RECORDS[:4], [])  # 18 simulated hours: nothing is 3 days old
    transactions, _ = read_session(s3, "scored", T0.date())
    with pytest.raises(ValueError, match="too short"):
        label_session(transactions, read_chargebacks(s3, "scored"))


def test_the_result_is_shaped_like_a_generated_dataset_and_splits_by_day():
    reference = generate_dataset(DatasetParams(seed=3, n_cards=200, n_merchants=150, days=2))
    labelled, _ = labelled_session([letter(1, 6, 30)])
    dataset = to_dataset(labelled, reference)
    assert list(dataset.transactions.columns) == list(reference.transactions.columns)
    assert dataset.transactions["is_fraud"].dtype == reference.transactions["is_fraud"].dtype
    assert dataset.params.start == "2026-11-28" and dataset.params.days == 3  # hours 0..66
    assert dataset.params.seed == 0  # live data, not generated
    parts = time_split(dataset.transactions, dataset.params.start, dataset.params.days, 1, 1)
    train, valid, test = parts
    assert len(train) + len(valid) + len(test) == len(dataset.transactions)


def test_dry_run_reports_and_publishes_nothing(capsys):
    s3 = session_s3(RECORDS, [letter(1, 6, 30)])
    before = dict(s3.objects)
    args = ["build", "--date", "2026-11-28", "--version", "v1", "--scored-bucket", "scored"]
    assert main([*args, "--dry-run"], s3=s3) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["frauds_labelled"] == 1 and report["rows_labelled"] == 12
    assert s3.objects == before
