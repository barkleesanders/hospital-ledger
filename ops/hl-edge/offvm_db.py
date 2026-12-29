#!/usr/bin/env python3
"""The off-VM discovery database: created once from the publisher's state
bundle, then given any hospital the publisher's registry has seeded since.
Rows this lane discovered are never overwritten. Fails closed with no source.

Usage: offvm_db.py <database> <state.tar.gz>
"""
import gzip, os, shutil, sqlite3, sys, tarfile, tempfile

MEMBER = "hl-publish-tree/db/hospital_ledger.db"


def backup(db_path, out):
    """A consistent gzip copy even while another connection is writing."""
    with tempfile.TemporaryDirectory() as tmp:
        raw = os.path.join(tmp, "copy.db")
        a = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)  # a missing database is an error
        b = sqlite3.connect(raw)
        a.backup(b)
        b.close()
        a.close()
        with open(raw, "rb") as f, gzip.open(out + ".tmp", "wb") as g:
            shutil.copyfileobj(f, g)
        os.replace(out + ".tmp", out)


def main(db_path, bundle):
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "registry.db")
        with tarfile.open(bundle) as tf, tf.extractfile(MEMBER) as f, open(src, "wb") as out:
            out.write(f.read())
        if not os.path.exists(db_path):
            os.makedirs(os.path.dirname(db_path), exist_ok=True)
            shutil.move(src, db_path + ".tmp")
            os.replace(db_path + ".tmp", db_path)
            added = "created"
        else:
            db = sqlite3.connect(db_path, timeout=30)
            db.execute("ATTACH ? AS reg", (src,))
            cur = db.execute("""INSERT INTO mrf_seed SELECT * FROM reg.mrf_seed r WHERE r.mrf_url != ''
                AND r.ccn NOT IN (SELECT ccn FROM mrf_seed WHERE mrf_url != '')""")
            added = f"added {cur.rowcount} seed rows from the registry"
            db.commit()
            db.close()
    db = sqlite3.connect(db_path)
    n = db.execute("SELECT COUNT(DISTINCT ccn) FROM mrf_seed WHERE mrf_url != ''").fetchone()[0]
    print(f"discovery database: {added}; {n} hospitals seeded")


if __name__ == "__main__":
    if sys.argv[1] == "--backup":
        backup(*sys.argv[2:4])
    else:
        main(*sys.argv[1:3])
