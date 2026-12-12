"""scripts/check_doc_invariants.py — every failure branch against a synthetic git tree.

Each check replaced a sentence in AGENTS.md / CLAUDE.md, so a regression in the checker
silently re-opens the rule. The real repo is audited as a canary.
"""
import importlib.util
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("check_doc_invariants", REPO / "scripts" / "check_doc_invariants.py")
cdi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cdi)

AUDIT_PY = '''
from dataclasses import dataclass
from typing import Callable

@dataclass
class Claim:
    label: str
    where: str
    pattern: str
    truth: Callable[[], str]

CLAIMS = [
    Claim("README: widgets", "README.md", r"\\| Widgets \\| \\*\\*([\\d,]+)\\*\\*", lambda: "1,000"),
]
'''

ROUTER = """# router
- `scripts/predeploy_audit.py` and `ops/current-pipeline.md`.
- VM copy `hidden_files/vm_wave.py` is external and not checked.
"""


class DocInvariants(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.write("package.json", json.dumps({"scripts": {
            "deploy": "bash scripts/deploy.sh",
            "predeploy": "python3 scripts/predeploy_audit.py && bash scripts/verify.sh"}}))
        self.write("scripts/predeploy_audit.py", AUDIT_PY)
        self.write("scripts/publish.py", "client.put_object(Bucket='b', Key='k')\n")
        self.write("README.md", "| Widgets | **1,000** |\n")
        self.write("AGENTS.md", ROUTER)
        self.write("CLAUDE.md", "@AGENTS.md\n")
        self.write("ops/current-pipeline.md", "See `../README.md`.\n")

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def problems(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "add", "-A"], check=True)
        return cdi.audit(self.root)

    def assertProblem(self, problems, needle):
        self.assertTrue(any(needle in p for p in problems), f"{needle!r} not in {problems}")

    def test_clean_tree_passes(self):
        self.assertEqual(self.problems(), [])

    def test_r2_delete_in_python_fails(self):
        self.write("scripts/publish.py", "client.delete_object(Bucket='hl-mrf-parsed', Key=k)\n")
        self.assertProblem(self.problems(), "R2_NO_DELETE: scripts/publish.py:1")

    def test_r2_delete_via_worker_binding_fails(self):
        self.write("src/index.tsx", "await env.HL_MRF_PARSED.delete(key);\n")
        self.assertProblem(self.problems(), "R2_NO_DELETE: src/index.tsx:1")

    def test_r2_delete_via_cli_fails(self):
        self.write("ops/wave/clean.sh", "cf-auth.sh r2 objects delete --bucket-name hl-mrf-parsed x\n")
        self.assertProblem(self.problems(), "R2_NO_DELETE: ops/wave/clean.sh:1")

    def test_map_delete_is_not_r2(self):
        self.write("src/faq/cache.ts", "localBuckets.delete(k); map.delete(key);\n")
        self.assertEqual(self.problems(), [])

    def test_predeploy_without_copy_audit_fails(self):
        self.write("package.json", json.dumps({"scripts": {"deploy": "x", "predeploy": "bash scripts/verify.sh"}}))
        self.assertProblem(self.problems(), "PREDEPLOY_COPY")

    def test_claim_with_two_groups_fails(self):
        self.write("scripts/predeploy_audit.py", AUDIT_PY.replace("([\\d,]+)", "(([\\d,]+))"))
        self.assertProblem(self.problems(), "CLAIM_SHAPE")

    def test_unanchored_claim_fails(self):
        self.write("README.md", "| Gadgets | **1,000** |\n")
        self.assertProblem(self.problems(), "CLAIM_ANCHORED")

    def test_postponed_annotations_dataclass_loads(self):
        # The real predeploy_audit.py uses `from __future__ import annotations` + @dataclass,
        # which needs the module registered in sys.modules on Python <=3.14.
        self.write("scripts/predeploy_audit.py", "from __future__ import annotations\n" + AUDIT_PY)
        self.assertEqual(self.problems(), [])

    def test_empty_claim_table_is_unmeasured_not_pass(self):
        self.write("scripts/predeploy_audit.py", "CLAIMS = []\n")
        with self.assertRaises(cdi.Unmeasured):
            self.problems()

    def test_claude_md_must_import_router(self):
        self.write("CLAUDE.md", "# instructions\n")
        self.assertProblem(self.problems(), "CLAUDE.md must import")

    def test_dead_router_pointer_fails(self):
        self.write("AGENTS.md", ROUTER + "- `ops/hl-refresh-runbook.md`\n")
        self.assertProblem(self.problems(), "`ops/hl-refresh-runbook.md`, which does not exist")

    def test_orphan_doc_fails(self):
        self.write("ops/old-runbook.md", "# retired\n")
        self.assertProblem(self.problems(), "DOC_ROUTER: ops/old-runbook.md is linked from nowhere")

    def test_doc_reachable_transitively_passes(self):
        self.write("ops/current-pipeline.md", "See `../README.md` and [edge](edge-fetch.md).\n")
        self.write("ops/edge-fetch.md", "# edge\n")
        self.assertEqual(self.problems(), [])

    def test_real_repo_is_clean(self):
        self.assertEqual(cdi.audit(REPO), [])


if __name__ == "__main__":
    unittest.main()
