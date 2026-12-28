"""Ranged identity reads (2026-12-28, lane unjudged): the live sweep left 1,331 of 5,488 live
hospitals unjudged because a ZIP or XLSX cut at the first bytes cannot be opened and a JSON file
may state its identity in its last bytes. Each fixture is a whole file served only by ranges, so
the test also proves the reader never asks for the whole body.

* a zipped CSV larger than the head read     -> identity from the member named by the directory
* an XLSX in the CMS header-row layout       -> identity from the sheet's own cells (and NOT
                                                 'hospital_name' = 'last_updated_on', the value
                                                 the shared-strings shortcut would invent)
* a JSON file with the identity at its tail  -> identity from the last bytes
* sabotage: a web page, a legacy charge list, a zip of a legacy list, a sheet with an empty
  cell under hospital_name                   -> {} or the right cell, never a guess
"""
import io
import json
import os
import random
import sys
import unittest
import zipfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "scripts"))

import hl_source_identity as si  # noqa: E402

HEADER = "hospital_name,last_updated_on,version,hospital_location,hospital_address,license_number|TX\n"
VALUES = '"Example General Hospital",2026-01-01,2.0.0,"Example General Hospital","1 Main St, Austin, TX 78701",L-1\n'
WANT = {"hospital_name": "Example General Hospital", "location_name": "Example General Hospital",
        "hospital_address": "1 Main St, Austin, TX 78701", "license_number": "L-1"}


_HEX = random.Random(1).randbytes(1 << 21).hex()          # incompressible text, built once


def noise(n, seed=1):
    """n short lines of text that does not compress, so a fixture stays larger than one head read."""
    o = (seed * 7919) % (len(_HEX) - 40 * n - 1) if 40 * n < len(_HEX) else 0
    return "".join(_HEX[o + 40 * i:o + 40 * i + 39] + "\n" for i in range(n))


def cell(i):
    return _HEX[(i * 37) % (len(_HEX) - 40):][:36]


class Ranged:
    """A file served by ranges only; records what was asked for."""
    def __init__(self, blob):
        self.blob, self.asked = blob, 0

    def __call__(self, start, end):
        got = self.blob[start:] if start < 0 else self.blob[start:end + 1]
        self.asked += len(got)
        return got


def zipped(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members:
            z.writestr(name, data)
    return buf.getvalue()


def xlsx(rows, shared_first=True):
    strings, cells, at = [], [], {}
    for ri, row in enumerate(rows, 1):
        cs = []
        for ci, val in enumerate(row):
            if val is None:
                continue
            ref = "ABCDEFGHIJ"[ci] + str(ri)
            if val not in at:
                at[val] = len(strings)
                strings.append(val)
            cs.append(f'<c r="{ref}" t="s"><v>{at[val]}</v></c>')
        cells.append(f'<row r="{ri}">{"".join(cs)}</row>')
    sheet = '<?xml version="1.0"?><worksheet><sheetData>' + "".join(cells) + "</sheetData></worksheet>"
    ss = '<?xml version="1.0"?><sst>' + "".join(f"<si><t>{s.replace('&', '&amp;')}</t></si>" for s in strings) + "</sst>"
    return zipped([("[Content_Types].xml", "<Types/>"), ("xl/workbook.xml", "<workbook/>"),
                   ("xl/sharedStrings.xml", ss), ("xl/worksheets/sheet1.xml", sheet)])


class ZipMember(unittest.TestCase):
    def test_zipped_csv_larger_than_the_head_read(self):
        blob = zipped([("readme.txt", "see the csv"), ("charges.csv", HEADER + VALUES + noise(60000))])
        self.assertGreater(len(blob), 1 << 20)
        self.assertEqual(si.extract_source_identity(blob[:1 << 18]), {})      # the head alone is unreadable
        r = Ranged(blob)
        self.assertEqual(si.extract_source_identity_ranged(r), (WANT, "zip-member"))
        self.assertLess(r.asked, len(blob))                                    # never the whole body

    def test_the_largest_csv_member_is_the_one_read_as_for_a_whole_zip(self):
        other = HEADER + VALUES.replace("Example General", "Sibling Campus")
        blob = zipped([("small.csv", other), ("big.csv", HEADER + VALUES + noise(20000))])
        self.assertEqual(si.extract_source_identity_ranged(Ranged(blob))[0], si.extract_source_identity(blob))

    def test_a_zipped_json_member(self):
        doc = json.dumps({"hospital_name": "Example General Hospital", "hospital_address": ["1 Main St, Austin, TX 78701"],
                          "standard_charge_information": [{"description": cell(i)} for i in range(12000)]})
        ident, path = si.extract_source_identity_ranged(Ranged(zipped([("a.json", doc)])))
        self.assertEqual((ident["hospital_name"], ident["hospital_address"], path),
                         ("Example General Hospital", "1 Main St, Austin, TX 78701", "zip-member"))

    def test_a_zip_of_a_legacy_list_is_no_identity(self):
        blob = zipped([("cdm.csv", "Procedure Code,Description,Price\n" + noise(30000))])
        self.assertEqual(si.extract_source_identity_ranged(Ranged(blob)), ({}, "none:zip-member-no-cms-header"))

    def test_a_zip_without_its_directory_is_no_identity(self):
        blob = zipped([("charges.csv", HEADER + VALUES + noise(30000))])
        self.assertEqual(si.extract_source_identity_ranged(lambda s, e: blob[:1 << 18] if s == 0 else b""),
                         ({}, "none:zip-directory-unreadable"))


class XlsxSheet(unittest.TestCase):
    ROWS = [HEADER.strip().split(","), ["Example General Hospital", "2026-01-01", "2.0.0", "Example General Hospital",
                                        "1 Main St, Austin, TX 78701", "L-1"]] + [["a", "b", "c"]] * 3

    def test_header_row_layout_reads_the_cells_not_the_next_shared_string(self):
        blob = xlsx(self.ROWS + [[str(i), cell(i), cell(i + 1)] for i in range(30000)])
        self.assertGreater(len(blob), 1 << 20)
        r = Ranged(blob)
        self.assertEqual(si.extract_source_identity_ranged(r), (WANT, "xlsx-sheet"))
        self.assertLess(r.asked, len(blob))

    def test_an_empty_cell_does_not_shift_a_value_under_another_key(self):
        rows = [self.ROWS[0], [None, "2026-01-01", "2.0.0", "Example General Hospital", "1 Main St, Austin, TX 78701", "L-1"]]
        ident, _ = si.extract_source_identity_ranged(Ranged(xlsx(rows + [[str(i), "x" * 50] for i in range(40000)])))
        self.assertNotIn("hospital_name", ident)
        self.assertEqual(ident["hospital_address"], "1 Main St, Austin, TX 78701")

    def test_a_sheet_with_no_cms_keys_is_no_identity(self):
        blob = xlsx([["Example General Hospital"], ["Code", "Description", "Price"]] + [[str(i), "x" * 50] for i in range(40000)])
        self.assertEqual(si.extract_source_identity_ranged(Ranged(blob)), ({}, "none:xlsx-no-cms-header"))


class JsonTail(unittest.TestCase):
    def test_identity_after_the_charge_list(self):
        items = ",".join(json.dumps({"description": "x" * 60, "n": i}) for i in range(8000))
        blob = ('{"standard_charge_information":[' + items + '],"hospital_name":"Example General Hospital",'
                '"hospital_address":["1 Main St, Austin, TX 78701"],"type_2_npi":["1234567893"]}').encode()
        self.assertEqual(si.extract_source_identity(blob[:1 << 18]), {})
        ident, path = si.extract_source_identity_ranged(Ranged(blob))
        self.assertEqual((ident, path), ({"hospital_name": "Example General Hospital",
                                          "hospital_address": "1 Main St, Austin, TX 78701",
                                          "type_2_npi": "1234567893"}, "json-tail"))

    def test_a_json_with_no_identity_anywhere(self):
        blob = ('[{"lastUpdated":"2022-01-01","item":[' + ",".join('{"description":"%s"}' % ("x" * 80) for _ in range(6000)) + "]}]").encode()
        self.assertEqual(si.extract_source_identity_ranged(Ranged(blob)), ({}, "none:json-no-identity-head-or-tail"))


class NeverAGuess(unittest.TestCase):
    def test_a_web_page_and_a_legacy_list(self):
        self.assertEqual(si.extract_source_identity_ranged(Ranged(b"<!doctype html><html><title>Example General Hospital</title>")),
                         ({}, "none:markup"))
        self.assertEqual(si.extract_source_identity_ranged(Ranged(b"EXAMPLE GENERAL HOSPITAL,,,\nCode,Description,Price\n1,a,2\n")),
                         ({}, "none:no-cms-header"))

    def test_a_reader_that_raises_or_returns_nothing(self):
        def boom(s, e):
            raise OSError("down")
        self.assertEqual(si.extract_source_identity_ranged(boom)[0], {})
        self.assertEqual(si.extract_source_identity_ranged(lambda s, e: None), ({}, "none:empty"))

    def test_what_the_head_reader_reads_is_unchanged(self):
        blob = (HEADER + VALUES).encode()
        self.assertEqual(si.extract_source_identity_ranged(Ranged(blob)), (si.extract_source_identity(blob), "head"))


class WholeSheetLayout(unittest.TestCase):
    def test_whole_xlsx_in_hand_never_reads_a_column_label_as_the_name(self):
        rows = [["hospital_name", "last_updated_on", "version", "hospital_address"],
                ["Example General Hospital", "2026-01-01", "2.0.0", "1 Main St, Austin, TX 78701"]]
        got = si.extract_source_identity(xlsx(rows))
        self.assertEqual(got.get("hospital_name"), "Example General Hospital")


if __name__ == "__main__":
    unittest.main()
