#!/usr/bin/env python3
"""follow_main app|probe — keep a deployed code copy on this host equal to Artifacts `main`.

No clone stays here. This host holds a repo-scoped read-only Artifacts token (TOKEN, 0600): it reads
main's SHA, and only when that differs from the deployed one streams `git archive main` as a tarball
from a temporary bare clone it deletes. The tarball is staged, checked, then installed file by file
(temp + rename). Anything that goes wrong keeps the last good copy and prints one loud line.

  app    ~/tools/hl-discovery/app   requirements.txt, ops/hl-edge/, scripts/   (.venv and db untouched)
  probe  ~/tools/hl-probe           ops/probe/ flat, plus the gate modules from scripts/

Never installed: a deny list that drops a pair the deployed one has, or code over a file that was
edited by hand here (it differs from what this script last installed AND from main).
Always exits 0 unless used wrongly: a runner carries on with what it has.
"""
import fcntl, hashlib, io, json, os, py_compile, subprocess, sys, tarfile, tempfile

TOKEN = os.path.expanduser("~/.config/hl-artifacts/hospital-ledger.token")
REMOTE_URL = "https://370916317cb5ba9f1162c8e420fa86b4.artifacts.cloudflare.net/git/default/hospital-ledger.git"
GATES = ("hl_admission.py", "hl_publish_gate.py", "hl_publish_gate_policy.json", "hl_r2_guard.py",
         "hl_source_identity.py", "hl_identity_denylist.json", "site_data_metrics.py",
         "validate_site_data.py", "hl_publish_run.py",
         # what publish_mini.py runs in the publish tree (sync_state.TREE_CODE)
         "slim_parsed.py", "slim_kernel.py", "slim_large.py", "canonical_stream.py", "patch_index_from_prices.py",
         "build_site_data.py", "make_manifest.py",
         # hospital submissions (run.sh submissions)
         "process_submissions.py", "mrf_parse.py", "hl_edge.py")
TARGETS = {
    "app": {"dir": "~/tools/hl-discovery/app", "paths": ["requirements.txt", "ops/hl-edge", "scripts"],
            "need": ["ops/hl-edge/offvm.sh", "ops/hl-edge/vm-run.sh", "scripts/promote_discoveries.py"]},
    "probe": {"dir": "~/tools/hl-probe", "paths": ["ops/probe", "scripts"],
              "need": ["run.sh", "universe.py", "cloud_consume.py", "follow_main.py", "hl_r2_guard.py", "hl_identity_denylist.json",
                       "hl_publish_gate.py", "hl_admission.py", "build_site_data.py"]},
}
# $1 = deployed SHA, rest = paths. stdout: "<sha>\n" then the tar.gz (nothing after the SHA when current).
SCRIPT = r'''
set -eu
have="$1"; shift
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
URL="''' + REMOTE_URL + r'''"
git ls-remote "$URL" refs/heads/main >"$T/head"
sha=$(cut -f1 "$T/head"); [ ${#sha} = 40 ]
echo "$sha"
[ "$sha" != "$have" ] || exit 0
git clone -q --bare --depth 1 --single-branch --branch main "$URL" "$T/src.git" >/dev/null
[ "$(git -C "$T/src.git" rev-parse HEAD)" = "$sha" ]
git -C "$T/src.git" archive --format=tar.gz "$sha" -- "$@"
'''


def fetch(have, paths):
    """(sha of main, tarball bytes or b'' when `have` is current)."""
    with open(TOKEN) as f:
        token = f.read().strip()
    # the token travels in the environment, never in argv
    env = dict(os.environ, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader",
               GIT_CONFIG_VALUE_0="Authorization: Bearer " + token, GIT_TERMINAL_PROMPT="0")
    r = subprocess.run(["bash", "-s", "--", have or "none", *paths],
                       input=SCRIPT.encode(), capture_output=True, timeout=600, env=env)
    if r.returncode:
        raise RuntimeError(f"Artifacts read rc={r.returncode}: {r.stderr.decode(errors='replace').strip()[-200:]}")
    head, _, body = r.stdout.partition(b"\n")
    sha = head.decode()
    if len(sha) != 40:
        raise RuntimeError("Artifacts read returned no SHA")
    return sha, body


def layout(target, name):
    """Repo path -> path under the deployed dir, or None when the file is not deployed."""
    if "__pycache__" in name:
        return None
    if target == "app":
        return name
    if name.startswith("ops/probe/"):
        return name[len("ops/probe/"):]
    base = name[len("scripts/"):] if name.startswith("scripts/") else None
    return base if base in GATES else None


def members(target, tarball):
    out = {}
    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as tf:
        for m in tf.getmembers():
            rel = layout(target, m.name)
            if m.isfile() and rel and not os.path.isabs(rel) and ".." not in rel.split("/"):
                out[rel] = (tf.extractfile(m).read(), m.mode)
    return out


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def deny(data):
    return {(e["ccn"], e["source_url"]) for e in json.loads(data)["entries"]}


def check(target, files, root, manifest, pending):
    """Refuse the whole update on any doubt."""
    missing = [n for n in TARGETS[target]["need"] if n not in files]
    if missing:
        raise RuntimeError(f"main lacks {missing}")
    with tempfile.TemporaryDirectory() as tmp:
        for rel, (data, _) in files.items():
            if not rel.endswith((".py", ".sh")):
                continue
            path = os.path.join(tmp, "f")
            with open(path, "wb") as f:
                f.write(data)
            if rel.endswith(".py"):
                py_compile.compile(path, cfile=os.path.join(tmp, "c"), doraise=True)
            elif subprocess.run(["bash", "-n", path], capture_output=True).returncode:
                raise RuntimeError(f"{rel} does not parse")
    edited = []
    for rel, (data, _) in files.items():
        now = read(os.path.join(root, rel))
        if now is None or now == data:
            continue
        if rel.endswith("hl_identity_denylist.json"):
            lost = deny(now) - deny(data)
            if lost:
                raise RuntimeError(f"main's {rel} drops {len(lost)} denied pair(s) this host has: add them to the repo")
        # `pending` = what an interrupted install was writing: its files are ours, not a hand edit
        if manifest and rel in manifest and digest(now) not in (manifest[rel], pending.get(rel)):
            edited.append(rel)
    if edited:
        raise RuntimeError(f"edited by hand here and not in main: {sorted(edited)[:5]}; merge it, then this updates")


def requirements(files, root):
    """A changed requirements.txt is installed into the copy's .venv BEFORE the code that needs it."""
    pip = os.path.join(root, ".venv", "bin", "pip")
    new = files.get("requirements.txt")
    if not new or not os.path.exists(pip) or read(os.path.join(root, "requirements.txt")) == new[0]:
        return
    with tempfile.NamedTemporaryFile(suffix=".txt") as f:
        f.write(new[0]); f.flush()
        r = subprocess.run([pip, "install", "-q", "-r", f.name], capture_output=True, text=True, timeout=900)
    if r.returncode:
        raise RuntimeError(f"new requirements.txt does not install: {r.stderr.strip()[-200:]}")


def save_record(state, record):
    os.makedirs(os.path.dirname(state), exist_ok=True)
    with open(state + ".tmp", "w") as f:
        json.dump(record, f)
    os.replace(state + ".tmp", state)


def install(files, root, manifest):
    changed = 0
    for rel, (data, mode) in sorted(files.items()):
        path = os.path.join(root, rel)
        if read(path) == data:
            continue
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".follow-tmp", "wb") as f:
            f.write(data)
        os.chmod(path + ".follow-tmp", 0o755 if mode & 0o100 else 0o644)
        os.replace(path + ".follow-tmp", path)
        changed += 1
    for rel in set(manifest) - set(files):      # removed from main, and still as we installed it
        data = read(os.path.join(root, rel))
        if data is not None and digest(data) == manifest[rel]:
            os.remove(os.path.join(root, rel))
            changed += 1
    return changed


def follow(target, root=None, state=None, fetch=fetch):
    """-> (ok, one line)."""
    spec = TARGETS[target]
    root = root or os.path.expanduser(spec["dir"])
    state = state or os.path.expanduser(f"~/.local/state/hl-follow/{target}.json")
    have = None
    try:
        try:
            with open(state) as f:
                record = json.load(f)
        except FileNotFoundError:
            record = {}
        have, manifest = record.get("sha"), record.get("files", {})
        # an update that adds names to GATES was installed by the copy that did not know them: read main again
        known = record.get("gates") == list(GATES)
        sha, tarball = fetch(have if known else None, spec["paths"])
        if not tarball:
            if sha != have:
                raise RuntimeError("no tarball for a new main")
            return True, f"follow-main {target}: current at {sha[:10]}"
        files = members(target, tarball)
        check(target, files, root, manifest, record.get("pending", {}))
        requirements(files, root)
        wanted = {r: digest(d) for r, (d, _) in files.items()}
        save_record(state, {"sha": have, "files": manifest, "pending": wanted, "gates": record.get("gates")})
        changed = install(files, root, manifest)
        save_record(state, {"sha": sha, "files": wanted, "gates": list(GATES)})
        return True, f"follow-main {target}: installed {sha[:10]} ({changed} files changed)"
    except Exception as e:
        return False, (f"FOLLOW-MAIN FAILED ({target}): {type(e).__name__}: {e}"[:500]
                       + f" -- running the last good copy ({(have or 'unrecorded')[:10]})")


def main(argv):
    if len(argv) != 1 or argv[0] not in TARGETS:
        print("usage: follow_main.py app|probe", file=sys.stderr)
        return 2
    target = argv[0]
    lock = None
    if target == "probe":       # never swap the publisher's code under a running consumer
        path = os.path.expanduser("~/.local/state/hl-probe/consume.lock")
        if os.path.exists(path):
            lock = open(path, "r+")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("follow-main probe: a consumer is running; update left for the next run", flush=True)
                return 0
    ok, line = follow(target)
    if lock:
        lock.close()
    print(line, file=sys.stdout if ok else sys.stderr, flush=True)
    flag = os.path.expanduser(f"~/.local/state/hl-probe/follow-failed-{target}")   # hl-monitor alerts on it
    if ok:
        if os.path.exists(flag):
            os.remove(flag)
    elif os.path.isdir(os.path.dirname(flag)):
        with open(flag, "w") as f:
            f.write(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
