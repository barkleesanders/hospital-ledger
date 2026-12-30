"""The publisher state bundle is built on this host; the alert and follow paths never need the Mini."""
import os, sys, tarfile, tempfile, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import follow_main, monitor, sync_state


def tree(holds="010001 held\n"):
    d = tempfile.mkdtemp()
    for rel in ("hl-fleet/publish_mini.py", "hl-fleet/gate/hl_publish_gate.py", "hl-fleet/verdicts/b1.tsv", "hl-fleet/data/header_aliases.json",
                "hl-publish-tree/scripts/build_site_data.py", "hl-publish-tree/db/hospital_ledger.db", "hl-fleet/verdicts/x.tsv.bak-1"):
        p = os.path.join(d, rel); os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f: f.write("x")
    with open(os.path.join(d, "hl-fleet/adjudicated_holds.txt"), "w") as f: f.write(holds)
    return d


def guard(body="def load_denylist(): pass\n"):
    d = tempfile.mkdtemp()
    for n, t in {**{n: "main" for n in sync_state.CODE}, "hl_r2_guard.py": body}.items():
        with open(os.path.join(d, n), "w") as f: f.write(t)
    return d


class State(unittest.TestCase):
    def test_packs_from_the_host_tree_without_backups(self):
        out = os.path.join(tempfile.mkdtemp(), "s.tar.gz")
        sync_state.pack(out, tree(), guard())
        with tarfile.open(out) as tf: names = set(tf.getnames())
        self.assertLessEqual(sync_state.NEEDED, names)
        self.assertFalse([n for n in names if ".bak" in n])

    def test_gate_and_tree_code_come_from_main_not_the_state_copy(self):
        out, code = os.path.join(tempfile.mkdtemp(), "s.tar.gz"), guard()
        sync_state.pack(out, tree(), code)                    # the state tree's own copies hold "x"
        with tarfile.open(out) as tf:
            for rel in ("hl-fleet/gate/hl_publish_gate.py", "hl-publish-tree/scripts/build_site_data.py"):
                self.assertEqual(tf.extractfile(rel).read(), b"main", rel)
        os.remove(os.path.join(code, "hl_admission.py"))
        with self.assertRaises(FileNotFoundError): sync_state.pack(out, tree(), code)

    def test_every_packed_code_file_is_deployed(self):
        self.assertLessEqual(set(sync_state.CODE), set(follow_main.GATES))
        scripts = os.path.join(HERE, "..", "..", "scripts")
        if os.path.isdir(scripts): self.assertFalse([n for n in follow_main.GATES if not os.path.exists(os.path.join(scripts, n))])

    def test_fails_closed(self):
        out = os.path.join(tempfile.mkdtemp(), "s.tar.gz")
        with self.assertRaises(SystemExit): sync_state.pack(out, tree(holds=""), guard())
        with self.assertRaises(RuntimeError): sync_state.pack(out, tree(), guard("pass\n"))
        with self.assertRaises(SystemExit): sync_state.restore(tree())     # never writes over live holds

    def test_no_mini_in_state_follow_or_alerts(self):
        for m in (sync_state, follow_main, monitor):
            with open(m.__file__) as f: self.assertNotIn("100.93.165.20", f.read(), m.__name__)

    def test_alert_has_no_mini_fallback(self):
        done = mock.Mock(returncode=0, stdout="fleet-o-1\n")
        with mock.patch.object(monitor.subprocess, "run", return_value=done) as run:
            self.assertEqual(monitor.relay("t"), "fleet-o-1")
        self.assertEqual(run.call_args.kwargs["env"]["FLEET_ALERT_SSH"], "false")
        with mock.patch.object(monitor.subprocess, "run", return_value=mock.Mock(returncode=2, stdout="")):
            self.assertIsNone(monitor.relay("t"))

    def test_two_syncs_at_once_do_not_share_a_temp_file(self):
        cache = os.path.join(tempfile.mkdtemp(), "state.tar.gz")
        real, nested = sync_state.pack, []
        def pack(out, *a):
            real(out, tree(), guard())
            if not nested:
                nested.append(1); sync_state.sync()      # a second run lands between pack and rename
        ran = mock.Mock(return_value=mock.Mock(stdout="hl-ingest build abc\n"))
        with mock.patch.object(sync_state, "CACHE", cache), mock.patch.object(sync_state, "pack", pack), \
             mock.patch.object(sync_state.subprocess, "run", ran), mock.patch.object(sync_state.r2_cloud, "put", return_value=True):
            self.assertEqual(sync_state.sync(), (cache, "oracle", "abc"))
        self.assertEqual(sorted(os.listdir(os.path.dirname(cache))), ["state.tar.gz", "state.tar.gz.json"])

    def test_token_expiry_is_said_early(self):
        import datetime
        now = datetime.datetime(2026, 12, 29, tzinfo=datetime.timezone.utc)
        d = tempfile.mkdtemp()
        for n, days in (("hospital-ledger", 365), ("hl-ingest", 10)):
            with open(os.path.join(d, n + ".token"), "w") as f: f.write(f"t?expires={int(now.timestamp()) + days * 86400}\n")
        self.assertEqual(set(monitor.token_problems(now, d)), {"token_hl-ingest"})
        self.assertEqual(len(monitor.token_problems(now, tempfile.mkdtemp())), 2)


if __name__ == "__main__":
    unittest.main()
