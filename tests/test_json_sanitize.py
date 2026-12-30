"""sanitize_json_control_chars: raw control bytes are escaped only inside strings,
and string state survives any chunk or scan-piece boundary."""
import importlib.util
from pathlib import Path
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
spec = importlib.util.spec_from_file_location("mrf_parse_sanitize", SCRIPTS / "mrf_parse.py")
mp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mp)

RAW = b'{\n\t"a\tb": "x\ny\\"\n\\\nz\x00", "c":\r\n"ok\\\\", "d": "\x1f"}\n'
WANT = (b'{\n\t"a\\u0009b": "x\\u000ay\\"\\u000a\\\nz\\u0000", "c":\r\n"ok\\\\", "d": "\\u001f"}\n')


class Sanitize(unittest.TestCase):
    def test_every_two_way_split(self):
        for cut in range(len(RAW) + 1):
            got = b"".join(mp.sanitize_json_control_chars([RAW[:cut], RAW[cut:]]))
            self.assertEqual(got, WANT, cut)

    def test_every_scan_piece_size(self):
        real = mp._JSON_SCAN_BYTES
        try:
            for size in range(1, 12):
                mp._JSON_SCAN_BYTES = size
                self.assertEqual(b"".join(mp.sanitize_json_control_chars([RAW])), WANT, size)
        finally:
            mp._JSON_SCAN_BYTES = real


if __name__ == "__main__":
    unittest.main()
