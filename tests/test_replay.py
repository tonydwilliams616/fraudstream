"""tests/test_replay.py - checks the DR replay of the scored archive.

What: the replay lists the right hourly folders, keeps each transaction once
      (first copy wins), sends them in event-time order as the simulator's
      original raw messages (no features, score or label), and a dry run sends
      nothing. S3, Kafka and the clock are faked.
Why:  replay is the only way transactions from a lost region reach DR; a wrong
      order would corrupt card histories, and leaking a score or label into
      the message would hand the model the answer.
"""

import gzip
import io
import json
from datetime import UTC, datetime

import pytest

from fraudstream.simulator.replay import hour_prefixes, load, main, replay


def record(txn, ts, card="c1", score=0.9):
    return {
        "transaction_id": txn,
        "timestamp": ts,
        "card_id": card,
        "merchant_id": "m1",
        "merchant_category": "grocery",
        "channel": "in_store",
        "merchant_lat": 51.5,
        "merchant_lon": -0.1,
        "amount": 12.5,
        "log_amount": 2.6,  # a feature - must not be replayed
        "score": score,
        "alert": False,
        "model_version": "1",
    }


class FakeS3:
    def __init__(self, files):
        self.files = files  # key -> list of records

    def get_paginator(self, _name):
        files = self.files

        class Pages:
            def paginate(self, Bucket, Prefix):
                return [{"Contents": [{"Key": k} for k in files if k.startswith(Prefix)]}]

        return Pages()

    def get_object(self, Bucket, Key):
        body = "\n".join(json.dumps(r) for r in self.files[Key]) + "\n"
        return {"Body": io.BytesIO(gzip.compress(body.encode()))}


class FakeSink:
    def __init__(self):
        self.sent, self.delivered, self.failed, self.flushed = [], 0, 0, False

    def send(self, message):
        self.sent.append(message)
        self.delivered += 1

    def flush(self):
        self.flushed = True


class NoWait:
    def wait(self):
        pass


FILES = {
    "scored/dt=2026-12-16/hour=14/1400-a.jsonl.gz": [
        record("t2", "2026-12-20T10:00:05+00:00"),
        record("t1", "2026-12-20T10:00:01+00:00"),
    ],
    "scored/dt=2026-12-16/hour=14/1401-b.jsonl.gz": [
        record("t1", "2026-12-20T10:00:01+00:00", score=0.1),  # crash duplicate
        record("t3", "2026-12-20T10:00:03+00:00", card="c2"),
    ],
    "scored/dt=2026-12-16/hour=15/1500-a.jsonl.gz": [record("t9", "2026-12-20T11:00:00+00:00")],
}


def test_hour_prefixes_cover_the_window_and_cross_midnight():
    got = hour_prefixes(
        datetime(2026, 12, 16, 23, tzinfo=UTC), datetime(2026, 12, 17, 1, tzinfo=UTC)
    )
    assert got == ["scored/dt=2026-12-16/hour=23/", "scored/dt=2026-12-17/hour=00/"]
    with pytest.raises(ValueError):
        start = datetime(2026, 12, 16, 14, tzinfo=UTC)
        hour_prefixes(start, start)


def test_load_dedupes_and_orders_by_event_time_with_raw_fields_only():
    messages, counts = load(FakeS3(FILES), "b", ["scored/dt=2026-12-16/hour=14/"])
    assert [m["transaction_id"] for m in messages] == ["t1", "t3", "t2"]
    assert counts == {"files": 2, "records": 4, "duplicates": 1}
    assert set(messages[0]) == {
        "schema_version", "transaction_id", "timestamp", "card_id", "merchant_id",
        "merchant_category", "channel", "merchant_lat", "merchant_lon", "amount",
    }  # fmt: skip


def test_main_replays_the_window_in_order():
    sink = FakeSink()
    args = ["--from", "2026-12-16T14", "--to", "2026-12-16T16", "--bucket", "b"]
    assert main(args, env={}, s3=FakeS3(FILES), sink=sink, pacer=NoWait()) == 0
    assert [m["transaction_id"] for m in sink.sent] == ["t1", "t3", "t2", "t9"]
    assert sink.flushed


def test_dry_run_sends_nothing():
    sink = FakeSink()
    args = ["--from", "2026-12-16T14", "--to", "2026-12-16T15", "--bucket", "b", "--dry-run"]
    assert main(args, env={}, s3=FakeS3(FILES), sink=sink, pacer=NoWait()) == 0
    assert sink.sent == []


def test_replay_stops_when_asked():
    sink = FakeSink()
    messages = [{"transaction_id": str(i)} for i in range(5)]
    assert replay(messages, sink, NoWait(), stop=lambda: len(sink.sent) >= 2) == 2
