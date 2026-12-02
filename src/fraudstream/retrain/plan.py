"""fraudstream.retrain.plan - the retrain decisions, as plain functions (no AWS).

What:
  alarm_time()       when the drift alarm rang, from the EventBridge event that
                     the alarm's state change put on the retrain-request queue
  drift_window()     the clock hour of the scored archive that the breaching
                     drift check looked at (the hour before the alarm)
  readiness()        have enough simulated days AFTER the drift matured to train,
                     validate and test on? If not, when will they have?
  skip_days()        how many days of the live dataset come before the drift
                     (the pipeline's SkipDays parameter)
  next_version()     the next free live/vN
Concepts:
  - Two clocks. The alarm rings in REAL time; maturity is measured in SIMULATED
    (in-game) time, the timestamps on the transactions. The bridge is the
    archive: the first transaction scored in the drift window tells us the
    simulated time the drift had been seen by.
  - Conservative start. The drift may have started a little before that
    window (an earlier check can be "nearly" drifted), so training starts at
    the next simulated MIDNIGHT after it: whole days, all from the new world.
  - Maturity. A day can be used once every chargeback for it could have
    arrived: cut-off - 3 simulated days. We need train + valid + test whole
    days to have matured, so the retrain is ready once the session's newest
    transaction is (first new day + those days + 3 days).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime

import pandas as pd

from fraudstream.feedback.builder import MATURITY_DAYS
from fraudstream.monitoring.check import previous_hour

TRAIN_DAYS = 2  # short sessions: 2 days to learn from,
VALID_DAYS = 1  # 1 to choose the alert threshold on,
TEST_DAYS = 1  # and at least 1 for the honest final score
_VERSION = re.compile(r"^v(\d+)$")


def alarm_time(message_body: str) -> datetime:
    """When the alarm went into ALARM (UTC), from an EventBridge alarm event."""
    event = json.loads(message_body)
    if event.get("detail", {}).get("state", {}).get("value") != "ALARM":
        raise ValueError("not an alarm-state-change event into ALARM")
    return pd.Timestamp(event["time"]).tz_convert(UTC).to_pydatetime()


def drift_window(alarm_at: datetime) -> datetime:
    """Start of the hour the breaching check looked at.

    The check runs at hh:05 and reads the previous clock hour; the alarm fires
    a minute or two later, so the window is the hour before the alarm's hour.
    """
    return previous_hour(alarm_at)


def first_whole_day(seen_from: pd.Timestamp) -> pd.Timestamp:
    """The first simulated midnight at or after the drift was seen."""
    return pd.Timestamp(seen_from).ceil("D")


@dataclass(frozen=True)
class Readiness:
    ready: bool
    first_day: pd.Timestamp  # first whole post-drift day (simulated midnight)
    matured_until: pd.Timestamp  # cut-off - maturity: labels before this are complete
    needed_until: pd.Timestamp  # first_day + train + valid + test days
    ready_when_cutoff: pd.Timestamp  # the session's newest transaction must reach this

    def as_dict(self) -> dict:
        return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in vars(self).items()}


def readiness(
    seen_from: pd.Timestamp,
    cutoff: pd.Timestamp,
    train_days: int = TRAIN_DAYS,
    valid_days: int = VALID_DAYS,
    test_days: int = TEST_DAYS,
    maturity_days: float = MATURITY_DAYS,
) -> Readiness:
    """Whether enough post-drift days have matured as of `cutoff` (simulated time)."""
    first = first_whole_day(seen_from)
    maturity = pd.Timedelta(days=maturity_days)
    needed_until = first + pd.Timedelta(days=train_days + valid_days + test_days)
    matured_until = pd.Timestamp(cutoff) - maturity
    return Readiness(
        ready=matured_until >= needed_until,
        first_day=first,
        matured_until=matured_until,
        needed_until=needed_until,
        ready_when_cutoff=needed_until + maturity,
    )


def skip_days(dataset_first_timestamp: pd.Timestamp, first_day: pd.Timestamp) -> int:
    """Whole days between the dataset's first day and the first post-drift day."""
    start = pd.Timestamp(dataset_first_timestamp).normalize()
    days = (pd.Timestamp(first_day) - start).days
    if days < 0:
        raise ValueError("the drift was seen before the dataset starts")
    return days


def next_version(existing: list[str]) -> str:
    """The next free version after the existing ones, e.g. ['v1', 'v2'] -> 'v3'."""
    numbers = [int(m.group(1)) for v in existing if (m := _VERSION.match(v))]
    return f"v{max(numbers, default=0) + 1}"
