#!/usr/bin/env python3
"""Regression tests for the 2026-12-11 publish-stall heartbeat.

Incident: live generated_at stuck at 2026-12-09T11:19:24Z; the freshness
watch could see only THAT the data was old. Every wave / --retry-pending run
exits 0 on a transport deferral or a no-change wave, the 20-attempt
escalation was a log line, and each re-park overwrote the manifest's ts so
the backlog's age was unrecoverable. These tests pin the fix:

1. publish_backlog_info: stalled by attempts OR by age (first_parked_at).
2. park_for_retry keeps first_parked_at + the stall marker across re-parks.
3. note_publish_stall writes ONE PUBLISH-STALLED record per stall episode.
4. write_run_status: outcome, carried-forward last publish, never raises.
5. retry_pending_publish end-to-end (publish phase stubbed): a deferred retry
   on a stalled backlog leaves outcome=deferred + publish_stalled=true.

Run: ~/hospital-ledger/.venv/bin/python3 test_hl_wave_status.py
"""
import argparse
import importlib.util
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("hl_wave_status_ut", HERE / "hl_wave.py")
hw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hw)

NOW = datetime(2026, 12, 11, 18, 0, tzinfo=timezone.utc)
PATCHED = ("PENDING_PATH", "WAVE_LOG", "STATUS_PATH", "ROOT", "run_publish_phase",
           "record_success", "load_state", "load_index_ccns",
           "load_route_health", "save_route_health", "load_adjudicated_holds")


class Base(unittest.TestCase):
    CCN = "459801"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self._orig = {k: getattr(hw, k) for k in PATCHED}
        hw.PENDING_PATH = t / "hl_pending_publish.json"
        hw.WAVE_LOG = t / "hl_waves.jsonl"
        hw.STATUS_PATH = t / "hl_wave_status.json"
        hw.ROOT = t / "root"
        (hw.ROOT / "public/data/prices").mkdir(parents=True)
        (hw.ROOT / "public/data/prices" / f"{self.CCN}.json").write_text("{}")
        hw.load_adjudicated_holds = lambda path=None: set()
        hw._RUN.update({"outcome": None, "reason": "", "published_generated_at": None})

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(hw, k, v)
        self.tmp.cleanup()

    def pending(self, **kw):
        p = {"publish_ccns": [self.CCN], "attempts": 0, "next_retry_at": 0,
             "ts": "2026-12-11T17:00:00+00:00"}
        p.update(kw)
        hw.PENDING_PATH.write_text(json.dumps(p))
        return p

    def wave_records(self):
        if not hw.WAVE_LOG.exists():
            return []
        return [json.loads(l) for l in hw.WAVE_LOG.read_text().splitlines() if l]


class BacklogInfo(Base):
    def test_no_backlog(self):
        self.assertEqual(hw.publish_backlog_info(now=NOW),
                         {"pending_ccns": 0, "stalled": False})

    def test_fresh_backlog_not_stalled(self):
        self.pending(attempts=3, first_parked_at="2026-12-11T16:00:00+00:00")
        info = hw.publish_backlog_info(now=NOW)
        self.assertFalse(info["stalled"])
        self.assertEqual(info["parked_hours"], 2.0)

    def test_stalled_by_attempts(self):
        self.pending(attempts=hw.RETRY_MAX_ATTEMPTS)
        self.assertTrue(hw.publish_backlog_info(now=NOW)["stalled"])

    def test_stalled_by_age_from_first_parked(self):
        # ts is recent (re-parked 1h ago) but the episode began 2 days ago.
        self.pending(attempts=2, ts="2026-12-11T17:00:00+00:00",
                     first_parked_at="2026-12-09T12:00:00+00:00")
        info = hw.publish_backlog_info(now=NOW)
        self.assertTrue(info["stalled"])
        self.assertGreaterEqual(info["parked_hours"], hw.PUBLISH_STALL_HOURS)


class ParkKeepsEpisode(Base):
    def test_first_parked_at_survives_repark(self):
        hw.park_for_retry([self.CCN], 89, "base-verify-fail", "r2 read timeout", 1)
        first = json.loads(hw.PENDING_PATH.read_text())["first_parked_at"]
        p = json.loads(hw.PENDING_PATH.read_text())
        p["stall_recorded_at"] = "2026-12-10T00:00:00+00:00"
        hw.PENDING_PATH.write_text(json.dumps(p))
        hw.park_for_retry([self.CCN], 90, "base-verify-fail", "r2 read timeout", 2)
        p2 = json.loads(hw.PENDING_PATH.read_text())
        self.assertEqual(p2["first_parked_at"], first)
        self.assertEqual(p2["stall_recorded_at"], "2026-12-10T00:00:00+00:00")
        self.assertEqual(p2["attempts"], 2)

    def test_cleared_manifest_starts_new_episode(self):
        hw.park_for_retry([self.CCN], 89, "x", "", 1)
        hw.clear_pending()
        hw.park_for_retry([self.CCN], 90, "x", "", 0)
        self.assertNotIn("stall_recorded_at", json.loads(hw.PENDING_PATH.read_text()))


class StallRecord(Base):
    def test_one_record_per_episode(self):
        self.pending(attempts=hw.RETRY_MAX_ATTEMPTS)
        hw.note_publish_stall("t1")
        hw.note_publish_stall("t2")
        recs = [r for r in self.wave_records() if r.get("result") == "PUBLISH-STALLED"]
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["context"], "t1")
        self.assertEqual(recs[0]["pending_ccns"], 1)

    def test_no_record_when_healthy(self):
        self.pending(attempts=1, first_parked_at=datetime.now(timezone.utc).isoformat())
        info = hw.note_publish_stall("t")
        self.assertFalse(info["stalled"])
        self.assertEqual(self.wave_records(), [])


class RunStatus(Base):
    def test_published_then_no_change_carries_last_publish(self):
        hw.note_run("published", "wave 88", "2026-12-09T11:19:24Z")
        hw.write_run_status("wave", 0, now=datetime(2026, 12, 9, 11, 20, tzinfo=timezone.utc))
        hw._RUN.update({"outcome": None, "reason": "", "published_generated_at": None})
        hw.note_run("no-change", "wave 89")
        st = hw.write_run_status("wave", 0, now=NOW)
        self.assertEqual(st["outcome"], "no-change")
        self.assertEqual(st["last_published_generated_at"], "2026-12-09T11:19:24Z")
        self.assertEqual(st["last_published_at"], "2026-12-09T11:20:00+00:00")
        self.assertAlmostEqual(st["hours_since_publish"], 54.68, places=1)
        self.assertFalse(st["publish_stalled"])
        self.assertEqual(json.loads(hw.STATUS_PATH.read_text())["outcome"], "no-change")

    def test_failure_not_downgraded(self):
        hw.note_run("failed", "pervasive-probe-failure")
        hw.note_run("no-change")
        self.assertEqual(hw._RUN["outcome"], "failed")

    def test_crash_without_outcome(self):
        st = hw.write_run_status("wave", 1, now=NOW)
        self.assertEqual(st["outcome"], "crashed")

    def test_unwritable_path_never_raises(self):
        self.assertIsNone(hw.write_run_status("wave", 0, path="/dev/null/nope.json"))

    def test_mode_detection(self):
        self.assertEqual(hw._run_mode(["--retry-pending"]), "retry-pending")
        self.assertEqual(hw._run_mode(["--chunk-ccns", "1"]), "chunk")
        self.assertEqual(hw._run_mode(["--wave-size", "50"]), "wave")


class RetryEndToEnd(Base):
    def setUp(self):
        super().setUp()
        hw.record_success = lambda std: None
        hw.load_state = lambda: {"waves_done": 88, "unpublished": []}
        hw.load_index_ccns = lambda: (set(), 5426)
        hw.load_route_health = lambda: {}
        hw.save_route_health = lambda h: None
        self.args = argparse.Namespace(dry_run=False, no_publish=False)

    def test_deferred_stalled_backlog_is_loud(self):
        self.pending(attempts=hw.RETRY_MAX_ATTEMPTS,
                     first_parked_at="2026-12-09T12:00:00+00:00")

        def deferred(*a, **k):
            hw.park_for_retry([self.CCN], 89, "base-verify-fail",
                              "R2 GET prices/index.json timed out",
                              hw.RETRY_MAX_ATTEMPTS + 1)
            return {"status": "deferred", "reason": "base-verify-fail",
                    "detail": "R2 GET prices/index.json timed out"}
        hw.run_publish_phase = deferred
        rc = hw.retry_pending_publish(self.args, {}, {})
        self.assertEqual(rc, 0)  # transport stays streak-neutral...
        st = hw.write_run_status("retry-pending", rc)
        self.assertEqual(st["outcome"], "deferred")  # ...but is now visible
        self.assertTrue(st["publish_stalled"])
        self.assertEqual(st["publish_backlog"]["first_parked_at"],
                         "2026-12-09T12:00:00+00:00")
        self.assertEqual(len([r for r in self.wave_records()
                              if r.get("result") == "PUBLISH-STALLED"]), 1)

    def test_published_retry_records_generated_at(self):
        self.pending(attempts=4)
        hw.run_publish_phase = lambda *a, **k: {
            "status": "published", "publish_ccns": [self.CCN],
            "generated_at": "2026-12-11T18:30:00Z"}
        self.assertEqual(hw.retry_pending_publish(self.args, {}, {}), 0)
        st = hw.write_run_status("retry-pending", 0)
        self.assertEqual(st["outcome"], "published")
        self.assertEqual(st["last_published_generated_at"], "2026-12-11T18:30:00Z")


if __name__ == "__main__":
    unittest.main(verbosity=1)
