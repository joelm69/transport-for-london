"""Snapshots must behave like one long-running collector: changes only, one file per hour."""

import copy
import gzip
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from scripts import snapshot_service as service
from src.clients.tfl import TflRequestError
from src.storage.lake import LocalLake

START = datetime(2026, 12, 30, 10, 50, tzinfo=timezone.utc)


class FakeClient:
    """Corridor feed changes when told to; every other feed is down."""

    status = "Good"
    down = False

    def get_json(self, path, params=None):
        if self.down or path not in ("/Road/all/Disruption", "/Road/all/Status"):
            raise TflRequestError("ConnectionError", path, 1)
        data = [] if path.endswith("Disruption") else [
            {"id": i, "displayName": i, "statusSeverity": self.status, "statusSeverityDescription": "x"}
            for i in (f"a{n}" for n in range(30))]
        return SimpleNamespace(data=data, status=200, attempts=1, latency_ms=1)


class Store:
    saved, version = {}, 0

    def load(self):
        return json.loads(json.dumps(self.saved)), self.version

    def save(self, state, version):
        assert version == self.version
        self.saved, self.version = copy.deepcopy(json.loads(json.dumps(state))), version + 1


def rows(root, pattern):
    return [json.loads(line) for path in sorted(root.glob(pattern))
            for line in gzip.decompress(path.read_bytes()).decode().splitlines()]


def play(tmp_path, minutes, client=None, change_at=None):
    client, store = client or FakeClient(), Store()
    for minute in minutes:
        if change_at is not None and minute >= change_at:
            client.status = "Serious"
        at = START + timedelta(minutes=minute)
        service.snapshot(client, LocalLake(tmp_path), store.load, store.save, now=lambda: at)
    return store


def test_one_file_per_hour_with_every_poll(tmp_path):
    play(tmp_path, range(0, 75, 5))   # 10:50 ... 12:00
    files = sorted(p.name for p in tmp_path.glob("coverage/road/**/*.gz"))
    assert files == ["coverage_20261230T105000Z.jsonl.gz", "coverage_20261230T110000Z.jsonl.gz"]
    assert len(rows(tmp_path, "coverage/road/**/*.gz")) == 14
    # A failing feed is still recorded.
    assert len(rows(tmp_path, "coverage/bikepoint/**/*.gz")) == 14


def test_only_changes_are_stored_after_the_baseline(tmp_path):
    play(tmp_path, range(0, 75, 5), change_at=20)
    changes = rows(tmp_path, "processed/road_corridor_changes/**/*.gz")
    kinds = [c["change_type"] for c in changes]
    assert set(kinds) == {"BASELINE", "UPDATE"} and kinds.count("BASELINE") == kinds.count("UPDATE")


def test_one_missed_snapshot_continues_but_a_long_gap_starts_afresh(tmp_path):
    def baselines(root, minutes):
        play(root, minutes)
        return sum(r["raw_reason"] == "baseline" for r in rows(root, "coverage/road/**/*.gz"))

    assert baselines(tmp_path / "a", [0, 10, 60, 70]) == 2   # 50-minute gap
    assert baselines(tmp_path / "b", [0, 10, 20]) == 1   # one missed snapshot


def test_long_feed_outage_ends_in_a_baseline(tmp_path):
    client, store = FakeClient(), Store()
    for minute in range(0, 75, 5):
        client.down = 10 <= minute <= 30
        at = START + timedelta(minutes=minute)
        service.snapshot(client, LocalLake(tmp_path), store.load, store.save, now=lambda: at)
    reasons = [r["raw_reason"] for r in rows(tmp_path, "coverage/road/**/*.gz")]
    assert reasons.count("baseline") == 2


def test_rerun_after_a_crash_before_saving_publishes_once(tmp_path):
    store = play(tmp_path, [0, 5])
    before = (copy.deepcopy(store.saved), store.version)
    for _ in range(2):   # the first attempt publishes 10:00's file, then its state is lost
        store.saved, store.version = copy.deepcopy(before[0]), before[1]
        service.snapshot(FakeClient(), LocalLake(tmp_path), store.load, store.save,
                         now=lambda: START + timedelta(minutes=10))
    assert len(rows(tmp_path, "coverage/road/**/*.gz")) == 2
