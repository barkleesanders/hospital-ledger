#!/usr/bin/env python3
"""Tests for the 2026-12-15 self-healing pass (bead home-128ef):
route-health summary, running heartbeat, mini_fetch contract, the stall
watchdog (detect / bounded resume / one alert per episode / recovery), and
the boot self-check (unit reinstall + enable, logged).

Run: ~/hospital-ledger/.venv/bin/python3 test_hl_wave_watchdog.py
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import hl_wave_health as hh
import hl_wave_watchdog as wd
import mini_fetch as mf

spec = importlib.util.spec_from_file_location("hl_wave_wd_ut", HERE / "hl_wave.py")
hw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hw)

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=hh.UTC)


def iso(dt):
    return dt.isoformat()


class RouteHealth(unittest.TestCase):
    def test_mini_route_as_found_on_2026_12_15_is_dead(self):
        # The live record from the Dec-15 RESULT: consec_fail=10, last_ok=null.
        s = hh.route_summary({"mrf_mini": {"consec_fail": 10, "cooldown_until": 0,
                                           "last_ok": None, "last_fail": iso(NOW)}}, now=NOW)
        self.assertEqual(s["mrf_mini"]["state"], "dead")
        self.assertEqual(hh.dead_routes(s), ["mrf_mini"])

    def test_states(self):
        h = {"a": {"consec_fail": 0, "last_ok": iso(NOW)},
             "b": {"consec_fail": 1, "last_ok": iso(NOW)},
             "c": {"consec_fail": 3, "last_ok": iso(NOW - timedelta(hours=1)),
                   "cooldown_until": NOW.timestamp() + 600},
             "d": {"consec_fail": 3, "last_ok": iso(NOW - timedelta(hours=25))},
             "e": "garbage"}
        s = hh.route_summary(h, now=NOW)
        self.assertEqual([s[k]["state"] for k in "abcde"],
                         ["ok", "failing", "cooldown", "dead", "unknown"])

    def test_note_route_records_cause_and_streak_start(self):
        orig = hw.save_route_health
        hw.save_route_health = lambda h: None
        try:
            h = {}
            hw.note_route(h, "mrf_mini", False, "mini: ssh rc=255: Connection refused")
            first = h["mrf_mini"]["first_fail_at"]
            hw.note_route(h, "mrf_mini", False, "again")
            self.assertEqual(h["mrf_mini"]["first_fail_at"], first)
            self.assertEqual(h["mrf_mini"]["last_error"], "again")
            hw.note_route(h, "mrf_mini", True)
            self.assertNotIn("first_fail_at", h["mrf_mini"])
            self.assertEqual(h["mrf_mini"]["consec_fail"], 0)
        finally:
            hw.save_route_health = orig


class Heartbeat(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = Path(self.tmp.name) / "hl_wave_status.json"
        self._lrh = hw.load_route_health
        hw.load_route_health = lambda: {"mrf_mini": {"consec_fail": 10, "last_ok": None}}
        hw._RUN.pop("started_at", None)

    def tearDown(self):
        hw.load_route_health = self._lrh
        hw._RUN.pop("started_at", None)
        self.tmp.cleanup()

    def test_running_then_final_status(self):
        self.p.write_text(json.dumps({"outcome": "no-change", "reason": "wave 93",
                                      "last_published_generated_at": "2026-12-13T13:01:10Z"}))
        s = hw.write_running_heartbeat("wave", path=self.p, now=NOW)
        self.assertEqual(s["outcome"], "running")
        self.assertEqual(s["pid"], os.getpid())
        self.assertEqual(s["previous_outcome"], "no-change")
        self.assertEqual(s["dead_routes"], ["mrf_mini"])
        self.assertEqual(s["last_published_generated_at"], "2026-12-13T13:01:10Z")
        orig = hw.publish_backlog_info
        hw.publish_backlog_info = lambda now=None: {"pending_ccns": 0, "stalled": False}
        try:
            f = hw.write_run_status("wave", 0, path=self.p, now=NOW + timedelta(minutes=7))
        finally:
            hw.publish_backlog_info = orig
        self.assertEqual(f["duration_s"], 420.0)
        self.assertEqual(f["routes"]["mrf_mini"]["state"], "dead")

    def test_wave_mode_mirrors_to_wave_status_and_retry_does_not(self):
        mirror = self.p.with_name("hl_wave_status_wave.json")
        self.assertFalse(mirror.exists())
        hw.write_running_heartbeat("wave", path=self.p, now=NOW)
        self.assertTrue(mirror.exists())
        m1 = mirror.read_text()
        self.assertEqual(json.loads(m1)["mode"], "wave")
        # A retry-pending run rewrites the shared file only; the mirror keeps
        # the wave record the watchdog judges wave incidents by.
        hw.write_running_heartbeat("retry-pending", path=self.p, now=NOW + timedelta(minutes=20))
        self.assertEqual(mirror.read_text(), m1)
        self.assertEqual(json.loads(self.p.read_text())["mode"], "retry-pending")


class MiniFetch(unittest.TestCase):
    def test_parse_200_with_redirect_headers(self):
        out = ("200\n0\n\nHTTP/1.1 301 Moved\nLocation: x\n\nHTTP/2 200\nETag: \"abc\"\n\n"
               + mf.MARK + "\naGVsbG8=\n")
        r = mf.parse_output(out)
        self.assertEqual((r["status"], r["headers"].get("etag"), r["body_b64"], r["error"]),
                         (200, '"abc"', "aGVsbG8=", None))

    def test_curl_failure_carries_cause(self):
        r = mf.parse_output("000\n6\ncurl: (6) Could not resolve host: x\n\n" + mf.MARK + "\n")
        self.assertIsNone(r["status"])
        self.assertIn("rc=6", r["error"])

    def test_partial_transfer_with_200_headers_is_an_error(self):
        # curl rc=18 (partial file) / rc=28 (timeout) can follow a full set of
        # 200 headers; the truncated body must never read as a success.
        for rc, err in ((18, "curl: (18) transfer closed with outstanding read data remaining"),
                        (28, "curl: (28) Operation timed out")):
            out = (f"200\n{rc}\n{err}\nHTTP/2 200\nContent-Length: 99999\n\n"
                   + mf.MARK + "\naGVsbG8=\n")
            r = mf.parse_output(out)
            self.assertIsNone(r["status"], f"rc={rc} must not yield a status")
            self.assertEqual(r["body_b64"], "")
            self.assertIn(f"rc={rc}", r["error"])
            self.assertIn("HTTP 200", r["error"])

    def test_ssh_failure_carries_cause(self):
        def runner(cmd, **kw):
            return SimpleNamespace(returncode=255, stdout="", stderr="ssh: connect to host x port 22: Connection refused")
        r = mf.fetch("https://e.x/a", runner=runner)
        self.assertIn("ssh rc=255", r["error"])
        self.assertIn("Connection refused", r["error"])

    def test_cors_key_goes_on_stdin_never_argv(self):
        seen = {}

        def runner(cmd, **kw):
            seen["cmd"], seen["input"] = cmd, kw.get("input")
            return SimpleNamespace(returncode=0, stdout="200\n0\n\n" + mf.MARK + "\n", stderr="")
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as fh:
            fh.write("HL_CORS_PROXY_KEY=sekret123\n")
        os.environ["HL_ENV_FILE"] = fh.name
        try:
            mf.fetch("https://e.x/a", via_proxy=True, runner=runner)
        finally:
            del os.environ["HL_ENV_FILE"]
            os.unlink(fh.name)
        self.assertNotIn("sekret123", " ".join(seen["cmd"]))
        self.assertIn("x-cors-key: sekret123", seen["input"])


class Watchdog(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.g = Path(self.tmp.name)
        self.P = wd.paths(self.g)
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def status(self, **kw):
        self.P["status"].write_text(json.dumps(kw))

    def runner(self, cmd, **kw):
        self.calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def run_check(self, now, active=False, alive=lambda pid: False):
        return wd.check(self.g, now=now, active=lambda u: active, runner=self.runner, alive=alive)

    def test_died_wave_alerts_once_resumes_with_backoff_then_recovers(self):
        self.status(outcome="running", mode="wave", pid=999999, started_at=iso(NOW - timedelta(minutes=30)),
                    heartbeat_at=iso(NOW - timedelta(minutes=15)), previous_outcome="no-change",
                    previous_reason="wave 93")
        r1 = self.run_check(NOW)
        self.assertEqual([a["type"] for a in r1["alerts"]], ["ALERT"])
        self.assertIn("pid 999999", r1["alerts"][0]["text"])
        self.assertEqual(self.calls, [])  # backoff: 300 s before attempt 1
        r2 = self.run_check(NOW + timedelta(minutes=6))
        self.assertEqual(r2["alerts"], [])  # same episode: no repeat page
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][-3:], ["start", "--no-block", "hl-pricing-wave.service"])
        # the resumed run is alive and beating
        self.status(outcome="running", mode="wave", pid=os.getpid(), started_at=iso(NOW + timedelta(minutes=7)),
                    heartbeat_at=iso(NOW + timedelta(minutes=9)))
        r3 = self.run_check(NOW + timedelta(minutes=10), alive=lambda pid: True)
        self.assertEqual([a["type"] for a in r3["alerts"]], ["RECOVERED"])
        self.assertIn("resume 1/3 rc=0", r3["alerts"][0]["text"])
        log = self.P["log"].read_text()
        self.assertIn("AUTOFIX resume (wave-died) attempt 1/3", log)

    def test_retry_overwrite_of_shared_status_cannot_hide_dead_wave(self):
        # The daily wave died; its record lives in the wave mirror.
        self.P["wave_status"].write_text(json.dumps(
            {"outcome": "running", "mode": "wave", "pid": 999999,
             "started_at": iso(NOW - timedelta(minutes=30)),
             "heartbeat_at": iso(NOW - timedelta(minutes=15)),
             "previous_outcome": "no-change", "previous_reason": "wave 93"}))
        # The 20-min retry-pending job then rewrites the SHARED status with a
        # benign outcome. That must neither hide the death nor close it.
        self.status(outcome="nothing-pending", mode="retry-pending", reason="", ts=iso(NOW))
        r1 = self.run_check(NOW)
        self.assertEqual([a["type"] for a in r1["alerts"]], ["ALERT"])
        self.assertIn("wave-died", r1["alerts"][0]["text"])
        r2 = self.run_check(NOW + timedelta(minutes=10))
        self.assertEqual(r2["alerts"], [])  # episode still open: no RECOVERED, no re-page
        state = json.loads(self.P["state"].read_text())
        self.assertIn("wave-died", state["episodes"])
        # Only a real wave-mode outcome in the mirror closes the episode.
        self.P["wave_status"].write_text(json.dumps(
            {"outcome": "no-change", "mode": "wave", "reason": "wave 95", "ts": iso(NOW + timedelta(minutes=12))}))
        r3 = self.run_check(NOW + timedelta(minutes=12))
        self.assertEqual([a["type"] for a in r3["alerts"]], ["RECOVERED"])

    def test_resume_never_while_unit_active_and_capped_per_24h(self):
        self.status(outcome="crashed", mode="wave", reason="RemoteProtocolError", exit_code=1, ts=iso(NOW))
        self.run_check(NOW, active=True)
        self.run_check(NOW + timedelta(minutes=30), active=True)
        self.assertEqual(self.calls, [])
        state = json.loads(self.P["state"].read_text())
        state["resumes"] = [{"at": iso(NOW + timedelta(minutes=m)), "kind": "x", "rc": 0} for m in (1, 2, 3)]
        self.P["state"].write_text(json.dumps(state))
        self.run_check(NOW + timedelta(hours=2))
        self.assertEqual(self.calls, [])
        self.assertIn("cap 3", self.P["log"].read_text())

    def test_backoff_never_exceeds_20_minutes(self):
        self.assertLessEqual(max(wd.RESUME_BACKOFF_S), 1200)

    def test_hung_wave_is_alert_only(self):
        self.status(outcome="running", mode="wave", pid=os.getpid(), started_at=iso(NOW - timedelta(hours=2)),
                    heartbeat_at=iso(NOW - timedelta(seconds=30)))
        r = self.run_check(NOW, alive=lambda pid: True)
        self.assertIn("wave-hung", r["alerts"][0]["episode"])
        self.assertIn("alert-only", r["alerts"][0]["text"])
        self.assertEqual(self.calls, [])

    def test_dead_route_alert_names_cause_and_healthy_routes(self):
        self.status(outcome="no-change", mode="wave", reason="wave 94")
        self.P["routes"].write_text(json.dumps({
            "mrf_mini": {"consec_fail": 10, "last_ok": None, "last_error": "mini: ssh rc=255"},
            "mrf_direct": {"consec_fail": 0, "last_ok": iso(NOW)}}))
        r = self.run_check(NOW)
        self.assertEqual(len(r["alerts"]), 1)
        t = r["alerts"][0]["text"]
        self.assertIn("route mrf_mini dead", t)
        self.assertIn("ssh rc=255", t)
        self.assertIn("['mrf_direct']", t)

    def test_publish_stalled_is_alert_only_and_verbatim(self):
        self.status(outcome="deferred", mode="retry-pending", publish_stalled=True,
                    publish_backlog={"pending_ccns": 3, "parked_hours": 30.5, "attempts": 21,
                                     "last_reason": "transport"})
        r = self.run_check(NOW)
        self.assertIn("backlog 3 CCNs / 30.5h attempts=21 last_reason='transport'", r["alerts"][0]["text"])
        self.assertEqual(self.calls, [])

    def test_missing_status_alerts(self):
        r = self.run_check(NOW)
        self.assertIn("status-missing", r["alerts"][0]["episode"])

    def test_relay_prints_each_alert_once(self):
        self.status(outcome="failed", mode="wave", reason="validation FAIL", ts=iso(NOW))
        self.run_check(NOW)
        first = wd.relay(self.g)
        self.assertEqual(len(first), 1)
        self.assertIn("validation FAIL", first[0])
        self.assertEqual(wd.relay(self.g), [])

    def test_run_bound_default_and_derived(self):
        b, basis = wd.run_bound(self.P["waves"])
        self.assertEqual(b, 2700)
        self.assertIn("default", basis)
        with open(self.P["waves"], "w") as fh:
            fh.writelines(json.dumps({"duration_s": d}) + "\n" for d in (300, 360, 420, 400, 380, 1500))
        b, _ = wd.run_bound(self.P["waves"])
        self.assertEqual(b, 4500)  # 3 x p95 (1500)


SELFCHECK = HERE / "hl_boot_selfcheck.sh"
FAKE_SYSTEMCTL = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_STATE/calls"
case "$1" in
  is-enabled) [ -f "$FAKE_STATE/enabled-$2" ] && echo enabled || echo disabled ;;
  enable) shift; [ "$1" = --now ] && shift; touch "$FAKE_STATE/enabled-$1" ;;
  daemon-reload) : ;;
esac
"""


class BootSelfcheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.src, self.dst, self.state = t / "src", t / "etc", t / "state"
        for d in (self.src, self.dst, self.state):
            d.mkdir()
        (self.src / "hl-pricing-wave.service").write_text("[Service]\nExecStart=/bin/true\n")
        (self.src / "hl-wave-watchdog.timer").write_text("[Timer]\nOnBootSec=2min\n[Install]\nWantedBy=timers.target\n")
        self.fake = t / "systemctl"
        self.fake.write_text(FAKE_SYSTEMCTL)
        self.fake.chmod(0o755)
        self.log = t / "selfcheck.log"

    def tearDown(self):
        self.tmp.cleanup()

    def run_sc(self, units="hl-pricing-wave.service hl-wave-watchdog.timer"):
        env = dict(os.environ, HL_UNIT_SRC_DIR=str(self.src), HL_UNIT_DIR=str(self.dst),
                   HL_SELFCHECK_LOG=str(self.log), HL_UNITS=units, HL_SYSTEMCTL=str(self.fake),
                   HL_SUDO="", FAKE_STATE=str(self.state))
        return subprocess.run(["bash", str(SELFCHECK)], env=env, capture_output=True, text=True,
                              timeout=60, check=False)

    def test_wiped_units_are_reinstalled_enabled_and_logged(self):
        r = self.run_sc()  # boot after the 18:20Z-style wipe: /etc empty
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.dst / "hl-pricing-wave.service").read_bytes(),
                         (self.src / "hl-pricing-wave.service").read_bytes())
        self.assertTrue((self.state / "enabled-hl-wave-watchdog.timer").exists())
        log = self.log.read_text()
        self.assertIn("AUTOFIX hl-pricing-wave.service missing -> reinstalled", log)
        self.assertIn("AUTOFIX hl-wave-watchdog.timer not-enabled -> enabled --now", log)
        self.assertRegex(log, r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ boot=\S+ RESULT rc=0")
        # second run: nothing to fix (idempotent)
        r2 = self.run_sc()
        self.assertEqual(r2.returncode, 0)
        self.assertNotIn("AUTOFIX", r2.stdout)

    def test_drifted_unit_is_replaced(self):
        self.run_sc()
        (self.dst / "hl-pricing-wave.service").write_text("[Service]\nExecStart=/bin/false\n")
        r = self.run_sc()
        self.assertIn("drifted -> reinstalled", r.stdout)
        self.assertEqual((self.dst / "hl-pricing-wave.service").read_bytes(),
                         (self.src / "hl-pricing-wave.service").read_bytes())

    def test_missing_durable_copy_fails_loud_and_synthesizes_nothing(self):
        r = self.run_sc(units="hl-counts-refresh.service")
        self.assertEqual(r.returncode, 1)
        self.assertIn("durable-copy-missing", r.stdout)
        self.assertFalse((self.dst / "hl-counts-refresh.service").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
