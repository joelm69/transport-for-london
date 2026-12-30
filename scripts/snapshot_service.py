"""Five-minute snapshots of rail status, station notices, bikes and roads (replaces the VM).

Cloud Scheduler calls this Cloud Run service every 5 minutes. Each call polls the four feeds
once with the same collectors the VM ran, then stops. What a collector keeps in memory between
polls (last seen records and the open hourly batches) is saved in one bucket object, so files
are still published once an hour and only changes are stored.

    python scripts/snapshot_service.py          # HTTP service on $PORT
    python scripts/snapshot_service.py --once   # one snapshot, e.g. a local test
"""

import gzip
import json
import logging
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from src.clients.tfl import TflClient  # noqa: E402
from src.collectors import bikepoint, line_status, road, stop_disruptions  # noqa: E402
from src.collectors.runner import make_writers  # noqa: E402
from src.storage.lake import GcsLake  # noqa: E402

logger = logging.getLogger("tfl.snapshot")

BUCKET = "transport_for_london_bucket"
GCP_PROJECT = "transport-for-london-511318"
STATE_PATH = os.getenv("STATE_PATH", "state/snapshots.json.gz")
# After a longer gap a collector starts afresh with a baseline, as it did when the VM restarted.
# Same limit as the session views (analytics/*/02_views.sql): one missed snapshot is tolerated.
MAX_GAP_SECONDS = 750
MEMORY = ("state", "baseline_done", "last_stored_hour", "last_stored_hash")


def build(client, lake, tmp_dir):
    """{dataset: collector}, each with its own writers."""
    def standard(module, cls):
        config = module.load_config()
        return cls(client, config, make_writers(lake, tmp_dir, config["dataset"]), "continuous")

    road_config = road.load_config()
    return {
        "line_status": standard(line_status, line_status.LineStatusCollector),
        "stop_disruptions": standard(stop_disruptions, stop_disruptions.StopDisruptionCollector),
        "bikepoint": standard(bikepoint, bikepoint.BikePointCollector),
        "road": road.RoadCollector(client, road_config, road.make_writers(lake, tmp_dir, road_config),
                                   "continuous"),
    }


def restore(collectors, saved, now):
    for name, collector in collectors.items():
        entry = saved.get(name)
        if not entry:
            continue
        for key, batch in entry["batches"].items():
            collector.writers[key].resume(batch["name"], batch["text"])
        if (now - datetime.fromisoformat(entry["saved_at"])).total_seconds() <= MAX_GAP_SECONDS:
            for field, value in entry["memory"].items():
                setattr(collector, field, value)


def dump(collector, saved_at):
    batches = {key: writer.open_batch() for key, writer in collector.writers.items()}
    return {
        "saved_at": saved_at.isoformat(),
        "memory": {f: getattr(collector, f) for f in MEMORY if hasattr(collector, f)},
        "batches": {key: batch for key, batch in batches.items() if batch},
    }


def snapshot(client, lake, load_state, save_state, now=lambda: datetime.now(timezone.utc)):
    """Poll every feed once. Returns {dataset: valid}; one failing feed never stops the others."""
    started = now()
    saved, version = load_state()
    with tempfile.TemporaryDirectory() as tmp_dir:
        collectors = build(client, lake, tmp_dir)
        restore(collectors, saved, started)

        def poll(name):
            collectors[name].now = now
            try:
                coverage = collectors[name].poll_once()
            except Exception:  # noqa: BLE001 - logged; the open batch stays in the state for next time
                logger.exception("%s failed", name)
                return False
            logger.info("%s valid=%s changes=%d warnings=%s errors=%s", name, coverage["valid"],
                        coverage["changes_written"], coverage["warnings"], coverage["errors"])
            return coverage["valid"]

        with ThreadPoolExecutor(len(collectors)) as pool:
            results = dict(zip(collectors, pool.map(poll, collectors)))
        # A feed with no valid poll keeps its old time, so a long TfL outage ends in a baseline.
        state = {name: dump(collector, started if results[name] or name not in saved
                            else datetime.fromisoformat(saved[name]["saved_at"]))
                 for name, collector in collectors.items()}
        save_state(state, version)
    return results


def gcs_state(bucket, path=STATE_PATH):
    """(load, save) for one bucket object. Saving fails if another run saved in between."""
    def load():
        blob = bucket.get_blob(path)
        if blob is None:
            return {}, 0
        # raw_download: the object is plain gzip bytes, never transcoded.
        data = blob.download_as_bytes(if_generation_match=blob.generation, raw_download=True)
        return json.loads(gzip.decompress(data)), blob.generation

    def save(state, generation):
        bucket.blob(path).upload_from_string(
            gzip.compress(json.dumps(state).encode("utf-8")), content_type="application/gzip",
            if_generation_match=generation)

    return load, save


def run_once():
    from google.cloud import storage

    client = storage.Client(project=GCP_PROJECT)
    lake = GcsLake(BUCKET, client=client)
    return snapshot(TflClient.from_environment(), lake, *gcs_state(client.bucket(BUCKET)))


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        try:
            results = run_once()
            status = 200 if all(results.values()) else 500
        except Exception:  # noqa: BLE001 - logged and reported as a failed call
            logger.exception("snapshot failed")
            results, status = {}, 500
        body = json.dumps(results).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if "--once" in sys.argv:
        print(run_once())
    else:
        # One request at a time on purpose: two snapshots must never share the state.
        HTTPServer(("", int(os.getenv("PORT", "8080"))), Handler).serve_forever()
