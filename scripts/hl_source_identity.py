#!/usr/bin/env python3
"""The source file's own stated identity, read from its header (remediation wave 4, lane D).

WHY THIS EXISTS
---------------
The publish gate (`hl_publish_gate`) decides identity from a canonical's `source_identity`:
what the source FILE says about itself, read from its header at build time. That read lives
on the Mini in `~/hl-fleet/remote_build.py::extract_source_identity`: untracked, untested from
here. Measured on the fleet's retained source files (2026-11-23), it returns NOTHING for 143 of
the hospitals whose files are retained, bound and live, and 108 of those are one cause:

* a UTF-8 byte-order mark in front of the header. `"﻿hospital_name"` is not
  `"hospital_name"`, so the CMS header row is not recognised (92 plain or zipped CSVs), and
  `"﻿{"` does not start with `{`, so a JSON file is read as a CSV (16 files).

Two smaller defects in the same function, both measured:

* the 2.0 CSV template names the facility column `hospital_location`; the reader knows only
  `location_name`, so those headers lose the one name the registry usually matches;
* a header row followed by a blank line (`\r\r\n` line ends: 224043 TaraVista) has no value
  row where the reader looks, and the header row itself is then read as a `key,value` meta
  row: the file's hospital_name is recorded as the literal text `last_updated_on`. An invented
  identity is worse than none. The mirror case is fixed with it: a `hospital_name,<value>`
  meta row in the first line was taken for a header row, with the same invented result.

This module is that function, in the repo, with those fixes and nothing else changed:
same keys, same 200-character cut, same read limits, same output shape. For every retained
file the fleet reader already reads, it returns the same identity (scripts/
prove_source_identity.sh measures that on the Mini). It is pure: bytes in, dict out; no
filesystem, network or clock.

An empty dict means the file's header carried no readable identity. It is never a guess: a web
page, a spreadsheet with no CMS header keys, or a custom layout whose first cell happens to be
a hospital's name yields {} and the gate treats that as no evidence.

Wiring it into `remote_build.py` on the Mini is a separate, owner-approved production change
(not done by the PR that added this file).
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import re
import struct
import zipfile
import zlib
from html import unescape as _unescape

_ID_KEYS = ("hospital_name", "location_name", "hospital_address",
            "hospital_address_city", "hospital_address_state",
            "hospital_address_zip", "type_2_npi", "npi", "ein",
            "hospital_ein", "license_number")
# Header spellings of an identity key that are read and then stored under the canonical key.
# `hospital_location` is the CMS 2.0 CSV template's name for `location_name`.
_KEY_ALIASES = {"npi": "type_2_npi", "hospital_ein": "ein", "hospital_location": "location_name"}
_READ_KEYS = _ID_KEYS + ("hospital_location",)
_HEADER_TOKENS = frozenset(_READ_KEYS + ("last_updated_on", "version"))
_HEAD = 1 << 18
_BOM = "﻿"


def _text(raw_head: bytes) -> str:
    """Decoded header text with a leading byte-order mark removed."""
    return raw_head.decode("utf-8", "replace").lstrip(_BOM)


def _si_from_text(text, into):
    for k in _READ_KEYS:
        if k in into:
            continue
        m = re.search(r'"%s"\s*:\s*' % k, text)
        if m:
            try:
                val, _ = json.JSONDecoder().raw_decode(text, m.end())
                if isinstance(val, list):
                    val = " | ".join(str(x) for x in val if isinstance(x, str))
                if isinstance(val, str) and val.strip():
                    into[k] = val.strip()[:200]
            except Exception:
                pass


def _si_from_csv_head(head_text, into):
    lines = head_text.splitlines()[:16]
    if not lines:
        return
    try:
        rows = list(csv.reader(io.StringIO("\n".join(lines))))
    except Exception:
        return
    # a blank line is not a row: with `\r\r\n` line ends the value row is two lines below the header
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        return
    r0 = [c.strip().lower() for c in rows[0]]
    # A header row lists several key NAMES. `hospital_name,Example General Hospital` is a meta
    # row (one key and its value), and must not send the reader to the row below for a value.
    header_row = "hospital_name" in r0 and \
        sum(1 for c in r0 if c.split("|")[0].strip() in _HEADER_TOKENS) >= 2
    if header_row and len(rows) > 1:
        for i, k in enumerate(r0):
            key = k.split("|")[0].strip()
            if key in _READ_KEYS and i < len(rows[1]) and rows[1][i].strip():
                into.setdefault(key, rows[1][i].strip()[:200])
    # `key,value` meta rows. The header row is a list of key NAMES, never a key and its value.
    for r in rows[1 if header_row else 0:14]:
        if len(r) >= 2 and r[1].strip():
            key = r[0].strip().lower().split("|")[0].strip()
            if key in _READ_KEYS:
                into.setdefault(key, r[1].strip()[:200])


def _si_from_head(head: str, into):
    if head.lstrip()[:1] in ("[", "{"):
        _si_from_text(head, into)
    else:
        _si_from_csv_head(head, into)


def extract_source_identity(raw: bytes) -> dict:
    """The identity a source file states in its own header: JSON header keys, the CSV header-row
    and meta-row forms, a ZIP's largest CSV member (or first JSON member), XLSX shared strings.
    Best-effort and fail-soft: any error yields what was read so far, usually {}."""
    into: dict = {}
    try:
        if raw[:2] == b"PK":
            zf = zipfile.ZipFile(io.BytesIO(raw))
            names = zf.namelist()
            if any(n.startswith("xl/") for n in names):
                if "xl/sharedStrings.xml" in names:
                    raw_ss = zf.read("xl/sharedStrings.xml")[:_HEAD]
                    strs = re.findall(r"<t[^>]*>([^<]{1,200})</t>", raw_ss.decode("utf-8", "replace"))
                    low = [s.strip().lower() for s in strs]
                    # In the CMS header-ROW layout the string after a key is the next key, not
                    # its value ('hospital_name' = 'last_updated_on', CCN 250782): read the cells.
                    if any(s == "hospital_name" and i + 1 < len(low) and
                           low[i + 1].split("|")[0] in _HEADER_TOKENS for i, s in enumerate(low)):
                        def read(a, b):
                            return raw[a:] if a < 0 else raw[a:b + 1]
                        _si_from_xlsx(read, _zip_entries(read), into)
                    else:
                        for i, s in enumerate(low):
                            if s in _READ_KEYS and i + 1 < len(strs) and strs[i + 1].strip():
                                into.setdefault(s, strs[i + 1].strip()[:200])
            else:
                csvs = [n for n in names if n.lower().endswith((".csv", ".txt"))]
                jsons = [n for n in names if n.lower().endswith(".json")]
                if csvs:
                    target = max(csvs, key=lambda n: zf.getinfo(n).file_size)
                    with zf.open(target) as mf:
                        _si_from_csv_head(_text(mf.read(_HEAD)), into)
                elif jsons:
                    with zf.open(jsons[0]) as mf:
                        _si_from_text(_text(mf.read(_HEAD)), into)
        elif raw[:2] == b"\x1f\x8b":
            with gzip.open(io.BytesIO(raw), "rt", encoding="utf-8", errors="replace") as f:
                head = f.read(_HEAD).lstrip(_BOM)
            _si_from_head(head, into)
        else:
            _si_from_head(_text(raw[:_HEAD]), into)
    except Exception:
        pass
    out: dict = {}
    for k, v in into.items():
        if k != "hospital_location":
            out.setdefault(_KEY_ALIASES.get(k, k), v)
    # a header that carries both spellings keeps its own `location_name`
    if into.get("hospital_location"):
        out.setdefault("location_name", into["hospital_location"])
    return out


# ---------------------------------------------------------------------------------------------
# Ranged reading (2026-12-28, lane unjudged). WHY: the weekly live sweep reads only the first
# bytes of each source. A ZIP or XLSX cut at any length is unreadable (its directory is at the
# END), and a JSON file may state its identity after the charge list, in its last bytes. Measured
# on the 2026-12-28T03:32Z sweep: 1,331 of 5,488 live hospitals were "no-header" for that reason
# and were never judged. This reader asks for the few byte ranges that hold the identity instead
# of the whole file: the head, then (ZIP/XLSX) the central directory and the head of ONE member,
# or (JSON) the tail. The identity rules are the ones above; nothing is inferred from a file
# name, a member name or a URL. It is pure apart from the `read` callable it is given.
# ---------------------------------------------------------------------------------------------

_TAIL = 1 << 16           # where a ZIP keeps its end-of-central-directory record
_CD_MAX = 1 << 22         # a central directory larger than this is not read
_MEMBER_COMP = 1 << 18    # compressed bytes of one member that are read
PATHS = ("head", "zip-member", "xlsx-sheet", "json-tail", "gzip-stream")


def _zip_entries(read, tail=None):
    """Central-directory entries [{'name','method','csize','usize','offset'}] of a ZIP read by
    ranges, or [] when the directory cannot be found. ZIP64 sizes/offsets are honoured."""
    tail = tail if tail is not None else (read(-_TAIL, None) or b"")
    i = tail.rfind(b"PK\x05\x06")
    if i < 0 or len(tail) - i < 22:
        return []
    _, _, _, _, n, cd_size, cd_off, _ = struct.unpack("<4sHHHHIIH", tail[i:i + 22])
    j = tail.rfind(b"PK\x06\x06", 0, i)
    if j >= 0 and len(tail) - j >= 56 and (cd_off == 0xFFFFFFFF or cd_size == 0xFFFFFFFF or n == 0xFFFF):
        cd_size, cd_off = struct.unpack("<QQ", tail[j + 40:j + 56])
    if cd_size <= 0 or cd_size > _CD_MAX:
        return []
    # the directory normally sits wholly inside the tail that was just read
    cd = tail[i - cd_size:i] if cd_size <= i and j < 0 else (read(cd_off, cd_off + cd_size - 1) or b"")
    if cd[:4] != b"PK\x01\x02":
        cd = read(cd_off, cd_off + cd_size - 1) or b""
    out, p = [], 0
    while p + 46 <= len(cd) and cd[p:p + 4] == b"PK\x01\x02":
        method, = struct.unpack("<H", cd[p + 10:p + 12])
        csize, usize, nlen, xlen, clen = struct.unpack("<IIHHH", cd[p + 20:p + 34])
        offset, = struct.unpack("<I", cd[p + 42:p + 46])
        name = cd[p + 46:p + 46 + nlen].decode("utf-8", "replace")
        extra = cd[p + 46 + nlen:p + 46 + nlen + xlen]
        q = 0
        while q + 4 <= len(extra):          # ZIP64 extended information
            hid, hlen = struct.unpack("<HH", extra[q:q + 4])
            if hid == 1:
                vals = extra[q + 4:q + 4 + hlen]
                for field in ("usize", "csize", "offset"):
                    cur = {"usize": usize, "csize": csize, "offset": offset}[field]
                    if cur == 0xFFFFFFFF and len(vals) >= 8:
                        v, = struct.unpack("<Q", vals[:8])
                        vals = vals[8:]
                        if field == "usize":
                            usize = v
                        elif field == "csize":
                            csize = v
                        else:
                            offset = v
            q += 4 + hlen
        out.append({"name": name, "method": method, "csize": csize, "usize": usize, "offset": offset})
        p += 46 + nlen + xlen + clen
    return out


def _member_head(read, entry, limit=_HEAD):
    """The first `limit` uncompressed bytes of one ZIP member, read by range. b'' when the member
    uses a compression this reader does not know (only stored and deflate are read)."""
    want = 30 + 1024 + min(entry["csize"], _MEMBER_COMP)
    blob = read(entry["offset"], entry["offset"] + want - 1) or b""
    if blob[:4] != b"PK\x03\x04" or len(blob) < 30:
        return b""
    nlen, xlen = struct.unpack("<HH", blob[26:30])
    data = blob[30 + nlen + xlen:30 + nlen + xlen + entry["csize"]]
    if entry["method"] == 0:
        return data[:limit]
    if entry["method"] != 8:
        return b""
    try:
        return zlib.decompressobj(-15).decompress(data, limit)
    except zlib.error:
        return b""


def _col(ref: str) -> int:
    n = 0
    for ch in ref:
        if ch.isalpha():
            n = n * 26 + (ord(ch.upper()) - 64)
    return n - 1


def _xlsx_rows(sheet_xml: str, shared: list, max_rows=16, max_cols=64) -> list:
    """The first rows of a worksheet as lists of cell text. Cells are placed by their own
    reference (`r="C2"`), so an empty cell cannot shift a value under another key."""
    rows = []
    for rm in re.finditer(r"<row\b[^>]*>(.*?)</row>", sheet_xml, re.S):
        cells = {}
        for cm in re.finditer(r"<c\b([^>]*?)(?:/>|>(.*?)</c>)", rm.group(1), re.S):
            attrs, body = cm.group(1), cm.group(2) or ""
            ref = re.search(r'\br="([A-Z]+)\d+"', attrs)
            typ = re.search(r'\bt="(\w+)"', attrs)
            idx = _col(ref.group(1)) if ref else len(cells)
            if idx >= max_cols:
                continue
            if typ and typ.group(1) == "inlineStr":
                val = "".join(re.findall(r"<t[^>]*>([^<]*)</t>", body))
            else:
                v = re.search(r"<v>([^<]*)</v>", body)
                val = v.group(1) if v else ""
                if typ and typ.group(1) == "s":
                    val = shared[int(val)] if val.isdigit() and int(val) < len(shared) else ""
            cells[idx] = _unescape(val)
        if cells:
            rows.append([cells.get(i, "") for i in range(max(cells) + 1)])
        if len(rows) >= max_rows:
            break
    return rows


def _si_from_xlsx(read, entries, into):
    by = {e["name"]: e for e in entries}
    sheets = sorted((n for n in by if re.match(r"xl/worksheets/[^/]+\.xml$", n)),
                    key=lambda n: (len(n), n))
    if not sheets:
        return
    shared = []
    if "xl/sharedStrings.xml" in by:
        ss = _member_head(read, by["xl/sharedStrings.xml"], 1 << 20).decode("utf-8", "replace")
        for sm in re.finditer(r"<si>(.*?)</si>|<si/>", ss, re.S):
            shared.append("".join(re.findall(r"<t[^>]*>([^<]*)</t>", sm.group(1) or "")))
    for name in sheets[:4]:                 # the CMS sheet is the first; a cover sheet may precede it
        xml = _member_head(read, by[name], 1 << 20).decode("utf-8", "replace")
        rows = _xlsx_rows(xml, shared)
        if not rows:
            continue
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\n").writerows(rows)
        got: dict = {}
        _si_from_csv_head(buf.getvalue(), got)
        if got:
            into.update(got)
            return


def _canonical_keys(into: dict) -> dict:
    out: dict = {}
    for k, v in into.items():
        if k != "hospital_location":
            out.setdefault(_KEY_ALIASES.get(k, k), v)
    if into.get("hospital_location"):
        out.setdefault("location_name", into["hospital_location"])
    return out


def extract_source_identity_ranged(read, head: bytes = None) -> tuple:
    """-> (identity, path). `read(start, end)` returns the bytes of the inclusive range, or the
    last `-start` bytes when `start` is negative (`end` is then None); None/b'' when it cannot.
    `path` names where the identity was found (one of PATHS) or why nothing was
    ('none:<what the file is>'). Never raises; an unreadable range yields ({}, 'none:...')."""
    try:
        head = head if head is not None else (read(0, _HEAD - 1) or b"")
        ident = extract_source_identity(head)
        if ident:
            return ident, "head"
        into: dict = {}
        if head[:2] == b"PK":
            entries = _zip_entries(read)
            if not entries:
                return {}, "none:zip-directory-unreadable"
            if any(e["name"].startswith("xl/") for e in entries):
                _si_from_xlsx(read, entries, into)
                return (_canonical_keys(into), "xlsx-sheet") if into else ({}, "none:xlsx-no-cms-header")
            csvs = [e for e in entries if e["name"].lower().endswith((".csv", ".txt"))]
            jsons = [e for e in entries if e["name"].lower().endswith(".json")]
            if csvs:
                target = max(csvs, key=lambda e: e["usize"])
                _si_from_csv_head(_text(_member_head(read, target)), into)
            elif jsons:
                _si_from_text(_text(_member_head(read, jsons[0])), into)
            else:
                inner = [e for e in entries if e["name"].lower().endswith((".xlsx", ".zip"))]
                return {}, "none:zip-holds-" + ("nested-archive" if inner else "no-csv-or-json")
            return (_canonical_keys(into), "zip-member") if into else ({}, "none:zip-member-no-cms-header")
        if head[:2] == b"\x1f\x8b":
            try:
                text = zlib.decompressobj(31).decompress(head, _HEAD).decode("utf-8", "replace").lstrip(_BOM)
            except zlib.error:
                return {}, "none:gzip-unreadable"
            _si_from_head(text, into)
            return (_canonical_keys(into), "gzip-stream") if into else ({}, "none:gzip-no-cms-header")
        text = _text(head)
        if text.lstrip()[:1] in ("{", "["):
            _si_from_text(_text(read(-_HEAD, None) or b""), into)
            return (_canonical_keys(into), "json-tail") if into else ({}, "none:json-no-identity-head-or-tail")
        if re.match(r"\s*<(!doctype|html|\?xml)", text, re.I):
            return {}, "none:markup"
        if not head:
            return {}, "none:empty"
        return {}, "none:no-cms-header"
    except Exception as e:  # fail soft, like the head reader
        return {}, f"none:error-{type(e).__name__}"
