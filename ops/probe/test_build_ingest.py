#!/usr/bin/env python3
"""build_ingest.sh compiles nothing on this host, and installs only two binaries that report the same build id. Stubs only."""
import os
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
DT = r'''#!/bin/bash
echo "dt $*" >> "$LOG"
arm() { printf '#!/bin/sh\necho "hl-ingest 0.1.0 build %s"\n' "$ARM_ID"; }
case "$1" in
  create) mkdir -p "$DT_STATE_DIR" ;;
  exec) case "$2" in *"cargo build"*) exit "${BUILD_RC:-0}" ;; esac ;;
  get) case "$2" in
      *aarch64*) arm > "$3" ;;
      */version) echo "hl-ingest 0.1.0 build $X86_ID" > "$3" ;;
      */sums) { arm | sha256sum; echo "${SUM_OF:-x86}" | sha256sum; } > "$3" ;;
      *) echo x86 > "$3" ;; esac ;;
esac
'''


class T(unittest.TestCase):
    def run_it(self, arm="42287ba91d375e27", x86="42287ba91d375e27", **env):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.home, self.lib, self.log = d.name, d.name + "/lib", d.name + "/log"
        stubs = {
            "tools/daytona-lane/dt": DT,
            ".config/hl-artifacts/hl-ingest.token": "t\n",
            "bin/git": '#!/bin/bash\nmkdir -p "${@: -1}/.git"\n',
            "bin/sudo": '#!/bin/bash\necho "sudo $*" >> "$LOG"\n',
            "bin/cargo": '#!/bin/bash\necho "cargo $*" >> "$LOG"\n',
        }
        for name, text in stubs.items():
            p = os.path.join(d.name, name)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(text)
            os.chmod(p, 0o755)
        e = {**os.environ, "HOME": d.name, "PATH": d.name + "/bin:" + os.environ["PATH"], "HL_CLOUD_LIB": self.lib, "LOG": self.log,
             "ARM_ID": arm, "X86_ID": x86, **env}
        r = subprocess.run(["bash", os.path.join(HERE, "build_ingest.sh")], env=e, capture_output=True, text=True)
        with open(self.log) as f:
            self.calls = f.read()
        return r

    def installed(self):
        return sorted(os.listdir(self.lib))

    def test_both_types_come_from_one_sandbox_and_nothing_compiles_here(self):
        r = self.run_it()
        self.assertEqual((r.returncode, self.installed()), (0, ["hl-ingest", "hl-ingest.x86_64"]), r.stderr)
        with open(self.lib + "/hl-ingest") as a, open(self.lib + "/hl-ingest.x86_64") as b:
            self.assertEqual((a.read()[:9], b.read()), ("#!/bin/sh", "x86\n"))
        build = next(x for x in self.calls.splitlines() if "cargo build" in x)
        for want in ("--target aarch64-unknown-linux-gnu", "--target x86_64-unknown-linux-gnu", "GNU_LINKER=aarch64-linux-gnu-gcc", "--locked"):
            self.assertIn(want, build)
        self.assertEqual(self.calls.count("dt create"), 1)
        self.assertEqual([x for x in self.calls.splitlines() if x.startswith(("sudo", "cargo"))], [])
        self.assertIn("installed parser build 42287ba91d375e27", r.stdout)
        self.assertIn("dt delete", self.calls)

    def test_different_ids_install_nothing(self):
        r = self.run_it(x86="52287ba91d375e27")
        self.assertEqual((r.returncode, self.installed()), (1, []))
        self.assertIn("build ids missing or different", r.stderr)
        self.assertIn("dt delete", self.calls)

    def test_a_damaged_download_installs_nothing(self):
        r = self.run_it(SUM_OF="something else")
        self.assertEqual((r.returncode, self.installed()), (1, []))
        self.assertIn("differs from the one built", r.stderr)

    def test_no_id_installs_nothing(self):
        self.assertEqual((self.run_it(arm="", x86="").returncode, self.installed()), (1, []))

    def test_a_failed_build_installs_nothing(self):
        self.assertNotEqual(self.run_it(BUILD_RC="3").returncode, 0)
        self.assertEqual(self.installed(), [])


if __name__ == "__main__":
    unittest.main()
