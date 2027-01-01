#!/usr/bin/env python3
"""The off-VM run end to end on a stand-in tree: killed mid-expand, then resumed.
Real runner, database builder, grant step and sink; stand-in harvest scripts and R2."""
import json, os, pathlib, shutil, signal, sqlite3, subprocess, sys, tarfile, tempfile, time, unittest

from test_hl_edge_resume import own_processes_only

SCRIPTS = pathlib.Path(__file__).resolve().parent
OPS = SCRIPTS.parent / "ops" / "hl-edge"
STEP = r'''
import json, os, sqlite3, sys, time
root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
name = os.path.basename(sys.argv[0])
open(os.path.join(root, "calls"), "a").write(name + "\n")
hang = os.path.join(root, "hang." + name)
if os.path.exists(hang):
    open(hang + ".on", "w").close(); time.sleep(600)
if name == "promote_discoveries.py":
    db = sqlite3.connect(os.path.join(root, "db", "hospital_ledger.db"))
    db.execute("INSERT INTO mrf_seed VALUES ('n1', 'https://new.invalid/a.csv')"); db.commit()
    json.dump({"new.invalid": {"status": "pending"}, "unbacked.invalid": {"status": "pending"}},
              open(os.path.join(os.environ["HL_GOAL_HIDDEN"], "grant_requests_pending.json"), "w"))
'''


class OffVm(unittest.TestCase):
    def setUp(self):
        t = self.t = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, t, True)
        self.app = t / "app"
        (self.app / "scripts").mkdir(parents=True)
        shutil.copytree(OPS, self.app / "ops" / "hl-edge")
        for n in ("cms_hpt_harvester.py", "cms_hpt_expand.py", "promote_discoveries.py"):
            (self.app / "scripts" / n).write_text(STEP)
        for n in ("cms_hpt_email_expand.py", "rediscover_mrf_urls.py", "hl_edge_guard.py", "hl_edge.py"):
            (self.app / "scripts" / n).write_text("")
        reg = t / "reg" / "hl-publish-tree" / "db"
        reg.mkdir(parents=True)
        db = sqlite3.connect(reg / "hospital_ledger.db")
        db.execute("CREATE TABLE mrf_seed (ccn TEXT, mrf_url TEXT)")
        db.execute("INSERT INTO mrf_seed VALUES ('a', 'https://old.invalid/a')")
        db.commit()
        db.close()
        with tarfile.open(t / "state.tar.gz", "w:gz") as tf:
            tf.add(reg / "hospital_ledger.db", "hl-publish-tree/db/hospital_ledger.db")
        r2 = t / "r2.py"
        r2.write_text("import shutil, sys, os\nd = os.environ['R2_DIR']\nos.makedirs(d, exist_ok=True)\n"
                      "if sys.argv[1] == '--get-file':\n    src = os.path.join(d, os.path.basename(sys.argv[2]))\n"
                      "    sys.exit(1) if not os.path.exists(src) else shutil.copy(src, sys.argv[3])\n"
                      "else:\n    shutil.copy(sys.argv[1], os.path.join(d, os.path.basename(sys.argv[2])))\n")
        (t / "env").write_text("HL_FETCH_TOKEN=x\n")
        self.env = dict(os.environ, HOME=str(t), PATH=own_processes_only(t), HL_OFFVM_STATE=str(t / "state"),
                        HL_OFFVM_ENV=str(t / "env"), HL_STATE_BUNDLE=str(t / "state.tar.gz"),
                        HL_R2_CLOUD=str(r2), R2_DIR=str(t / "r2"), HL_PUBLISH_TOKEN="x")

    def start(self, *args):
        return subprocess.Popen(["bash", str(self.app / "ops" / "hl-edge" / "offvm.sh"), *args],
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, start_new_session=True)

    def test_failed_follow_main_still_runs_the_last_good_copy(self):
        follow = self.t / "follow.py"
        follow.write_text("import sys\nsys.exit(1)\n")
        self.env["HL_FOLLOW"] = str(follow)
        p = self.start()
        out = p.communicate(timeout=120)[0]
        self.assertEqual(p.returncode, 0, out)
        self.assertEqual(out.count("FOLLOW-MAIN FAILED (app)"), 1, out)
        self.assertIn("RESULT: COMPLETE", (self.t / "r2" / "weekly-receipt.txt").read_text())

    def test_killed_run_resumes_and_grants_only_backed_hosts(self):
        hang = self.app / "hang.cms_hpt_expand.py"
        hang.touch()
        p = self.start()
        for _ in range(600):
            if pathlib.Path(str(hang) + ".on").exists():
                break
            time.sleep(0.1)
        os.killpg(p.pid, signal.SIGKILL)
        p.communicate()
        hang.unlink()
        p = self.start("--resume")
        out = p.communicate(timeout=120)[0]
        self.assertEqual(p.returncode, 0, out)
        self.assertIn("skip harvest", out)
        self.assertNotIn("FOLLOW-MAIN", out)          # no updater on this host: nothing said
        self.assertIn("promoted: 1 ", out)
        self.assertIn("granted (hosts newly marked granted this run): 1", out)
        self.assertIn("held hosts: unbacked.invalid", out)
        self.assertEqual((self.app / "calls").read_text().split().count("cms_hpt_harvester.py"), 1)
        self.assertIn("RESULT: COMPLETE", (self.t / "r2" / "weekly-receipt.txt").read_text())
        self.assertTrue((self.t / "r2" / "hospital_ledger.db.gz").stat().st_size)

    def test_lost_database_comes_back_from_r2(self):
        self.assertEqual(self.start().wait(timeout=120), 0)
        self.assertTrue(list((self.t / "r2").glob("hospital_ledger-*.db.gz")))
        shutil.rmtree(self.t / "state")
        p = self.start()
        out = p.communicate(timeout=120)[0]
        self.assertIn("restored from R2", out)
        db = sqlite3.connect(self.t / "state" / "db" / "hospital_ledger.db")
        self.assertTrue(db.execute("SELECT 1 FROM mrf_seed WHERE ccn='n1'").fetchone())

    def test_resume_with_nothing_unfinished_does_nothing(self):
        p = self.start("--resume")
        self.assertEqual(p.communicate(timeout=60)[0], "")
        self.assertFalse((self.app / "calls").exists())


if __name__ == "__main__":
    unittest.main()
