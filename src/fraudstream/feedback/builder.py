"""fraudstream.feedback.builder - turns one live session into a labelled training set.

What: read_session() reads one real date of the scored archive (one live
      session) and keeps each transaction once - its raw fields only.
      read_chargebacks() reads the chargeback feed. label_session() applies the
      two rules below and returns the labelled transactions with a report.
      to_dataset() wraps them as a Dataset the training pipeline already knows
      how to use: its Prepare step recomputes the features with the same
      FeatureBuilder as always, so there is one feature code path (no skew).
Concepts:
  - POINT-IN-TIME CORRECTNESS ("only what was known by then"). The set is
    built AS OF a cut-off - by default the last moment of simulated time the
    session reached. A transaction is fraud only if its chargeback had ARRIVED
    by then (known_at <= cut-off). Letters that arrived later are ignored and
    counted, so the rule is visible. Using them would let the model learn from
    the future (leakage) and make its test scores look better than it can be.
  - LABEL MATURITY ("only purchases old enough"). A recent purchase with no
    chargeback isn't proven legit - its letter may still be in the post. So
    transactions newer than cut-off minus the longest chargeback delay (3
    simulated days) are dropped; for everything older, "no letter" means legit.
  - LABEL NOISE. About 1 in 10 frauds is never reported, so it matures as
    "legit". Real fraud data always has this; the model learns from imperfect
    truth.
  - ONE SESSION AT A TIME. Each live session runs its own simulated clock
    (sessions on different days overlap in simulated time), so the cut-off and
    maturity are worked out per session - one real date of the archive.
  - The bank knows THAT a transaction was fraud, not which style, so labelled
    fraud gets fraud_type "chargeback".
"""

from __future__ import annotations

import gzip
import json
from datetime import date

import numpy as np
import pandas as pd

from fraudstream.generator.dataset import Dataset, DatasetParams
from fraudstream.monitoring.check import _keys
from fraudstream.simulator.events import MESSAGE_FIELDS

# The raw fields of a transaction, exactly as the simulator sends them (and the
# consumer archives them). Imported from the simulator, not the consumer, so this
# module runs in the pipeline image, which has no Kafka or Prometheus libraries.
RAW_FIELDS = MESSAGE_FIELDS
MATURITY_DAYS = 3.0  # = the simulator's longest chargeback delay (CHARGEBACK_MAX_DAYS)
LIVE_FRAUD_TYPE = "chargeback"
COLUMNS = [*RAW_FIELDS, "is_fraud", "fraud_type"]  # the same columns as a generated dataset


def read_session(s3, bucket: str, day: date, prefix: str = "scored") -> tuple[pd.DataFrame, int]:
    """One real date of the archive: each transaction once, in event-time order.

    Returns the transactions and how many duplicate records were dropped (the
    archive is at-least-once, so a crash can archive a transaction twice).
    """
    rows = []
    for key in _keys(s3, bucket, f"{prefix}/dt={day:%Y-%m-%d}/"):
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
        for line in gzip.decompress(body).decode().splitlines():
            if line.strip():
                record = json.loads(line)
                rows.append({field: record.get(field) for field in RAW_FIELDS})
    frame = pd.DataFrame(rows, columns=list(RAW_FIELDS))
    unique = frame.drop_duplicates("transaction_id", keep="first")
    unique = unique.assign(
        timestamp=pd.to_datetime(unique["timestamp"], utc=True, format="ISO8601")
    )
    unique = unique.sort_values(["timestamp", "transaction_id"], kind="stable")
    return unique.reset_index(drop=True), len(frame) - len(unique)


def read_chargebacks(s3, bucket: str, prefix: str = "labels/chargebacks") -> pd.DataFrame:
    """Every chargeback in the feed; one per transaction (the earliest to arrive)."""
    rows = []
    for key in _keys(s3, bucket, f"{prefix}/"):
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode()
        rows += [json.loads(line) for line in body.splitlines() if line.strip()]
    frame = pd.DataFrame(rows, columns=["transaction_id", "event_time", "known_at"])
    for column in ("event_time", "known_at"):
        frame[column] = pd.to_datetime(frame[column], utc=True, format="ISO8601")
    frame = frame.sort_values("known_at", kind="stable").drop_duplicates("transaction_id")
    return frame.reset_index(drop=True)


def label_session(
    transactions: pd.DataFrame,
    chargebacks: pd.DataFrame,
    cutoff: pd.Timestamp | None = None,
    maturity_days: float = MATURITY_DAYS,
) -> tuple[pd.DataFrame, dict]:
    """Label a session's transactions as of `cutoff`; drop the ones too young to know."""
    if transactions.empty:
        raise ValueError("no transactions in this session")
    cutoff = pd.Timestamp(cutoff) if cutoff is not None else transactions["timestamp"].max()
    mature_before = cutoff - pd.Timedelta(days=maturity_days)
    in_session = chargebacks["transaction_id"].isin(transactions["transaction_id"])
    known = chargebacks[in_session & (chargebacks["known_at"] <= cutoff)]
    arrived_later = chargebacks[in_session & (chargebacks["known_at"] > cutoff)]

    mature = transactions[transactions["timestamp"] <= mature_before].copy()
    if mature.empty:
        raise ValueError(
            f"no transaction is older than {maturity_days} simulated days before the cut-off "
            f"({cutoff.isoformat()}) - the session is too short to label"
        )
    is_fraud = mature["transaction_id"].isin(set(known["transaction_id"]))
    mature["is_fraud"] = is_fraud.astype(np.int8)
    mature["fraud_type"] = pd.Series(None, index=mature.index, dtype=object)
    mature.loc[is_fraud, "fraud_type"] = LIVE_FRAUD_TYPE
    for column in ("merchant_lat", "merchant_lon", "amount"):
        mature[column] = pd.to_numeric(mature[column], errors="coerce")  # None -> NaN, as generated

    frauds = int(is_fraud.sum())
    report = {
        "cutoff": cutoff.isoformat(),
        "maturity_days": maturity_days,
        "mature_before": mature_before.isoformat(),
        "transactions_in_session": len(transactions),
        "immature_dropped": len(transactions) - len(mature),
        "rows_labelled": len(mature),
        "frauds_labelled": frauds,
        "fraud_rate": round(frauds / len(mature), 5),
        "chargebacks_known_for_immature_rows": int(
            (~known["transaction_id"].isin(mature["transaction_id"])).sum()
        ),
        "chargebacks_after_cutoff_ignored": len(arrived_later),
        "first_timestamp": mature["timestamp"].min().isoformat(),
        "last_timestamp": mature["timestamp"].max().isoformat(),
    }
    return mature[COLUMNS].reset_index(drop=True), report


def to_dataset(labelled: pd.DataFrame, reference: Dataset) -> Dataset:
    """The labelled session as a Dataset, with the reference version's cards and shops.

    params describe the data, not a generator: seed 0 means "not generated -
    live data" (build.json beside the version says where it came from); start
    and days cover the simulated days present, which the pipeline's time split
    uses.
    """
    start = labelled["timestamp"].min().normalize()
    days = int((labelled["timestamp"].max().normalize() - start).days) + 1
    params = DatasetParams(
        seed=0,
        n_cards=len(reference.cards),
        n_merchants=len(reference.merchants),
        start=f"{start:%Y-%m-%d}",
        days=days,
        fraud_rate=round(float(labelled["is_fraud"].mean()), 5),
    )
    return Dataset(params, reference.cards, reference.merchants, labelled)
