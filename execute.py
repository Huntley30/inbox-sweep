"""Runs an approved plan. Never overwrites, never permanently deletes, never empties the bin.

  python execute.py plan.json                   dry run: checks everything, changes nothing,
                                                and prints an approval code for this exact plan
  python execute.py plan.json --apply CODE      run it (fails if the plan changed since)
  python execute.py --undo manifest.tsv         preview moving things back
  python execute.py --undo manifest.tsv --apply CODE

plan.json: {"items": [
  {"action": "move",  "tier": 0, "source": "...", "destination": "full new path", "note": ""},
  {"action": "trash", "tier": 1, "source": "...", "verify": "exact",   "keep": "path of the copy that stays"},
  {"action": "trash", "tier": 1, "source": "...", "verify": "content", "keep": "..."},
  {"action": "trash", "tier": 1, "source": "x.zip", "verify": "zip"},
  {"action": "trash", "tier": 1, "source": "setup.exe", "verify": "installer"},
  {"action": "trash", "tier": 2, "source": "...", "verify": "none", "note": "why"} ]}
A folder can only be trashed once it is empty, so no contents go unnoticed.
"""
import argparse
import csv
import ctypes
import datetime as dt
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

sys.dont_write_bytecode = True
import common as c
import scan


class Refused(Exception):
    """A safety rule blocked this item."""


# ---------------------------------------------------------------- soft delete

def _drive(path):
    return os.path.splitdrive(os.path.abspath(path))[0] + "\\"


def bin_usage(path):
    """(bytes, items) in the Recycle Bin of the drive holding path."""
    class INFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint32), ("i64Size", ctypes.c_int64), ("i64NumItems", ctypes.c_int64)]
    info = INFO()
    info.cbSize = ctypes.sizeof(info)
    if ctypes.windll.shell32.SHQueryRecycleBinW(_drive(path), ctypes.byref(info)):
        raise Refused("this drive has no Recycle Bin")
    return info.i64Size, info.i64NumItems


def recycle(path):
    """Send one path to the Recycle Bin and confirm that it arrived there."""
    if not c.WINDOWS:
        batch = Path.home() / ".Trash" / f"inbox-sweep-{dt.date.today()}"
        if sys.platform != "darwin":
            raise Refused("soft delete is only implemented for Windows and macOS")
        batch.mkdir(parents=True, exist_ok=True)
        target = batch / Path(path).name
        n = 1
        while os.path.lexists(target):
            target = batch / f"{Path(path).stem} ({n}){Path(path).suffix}"
            n += 1
        os.rename(path, target)
        return str(target)

    class OP(ctypes.Structure):
        _fields_ = [("hwnd", ctypes.c_void_p), ("wFunc", ctypes.c_uint), ("pFrom", ctypes.c_wchar_p),
                    ("pTo", ctypes.c_wchar_p), ("fFlags", ctypes.c_uint16), ("fAnyOperationsAborted", ctypes.c_int),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", ctypes.c_wchar_p)]
    path = os.path.abspath(path)
    if len(path) >= 260:
        raise Refused("path too long for the Recycle Bin")
    before = bin_usage(path)[1]
    # FO_DELETE; ALLOWUNDO | NOCONFIRMATION | SILENT | WANTNUKEWARNING. The last one makes
    # Windows ask before it would delete permanently, instead of doing so quietly.
    op = OP(None, 3, path + "\0", None, 0x40 | 0x10 | 0x4 | 0x4000, 0, None, None)
    code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if code or op.fAnyOperationsAborted or os.path.lexists(path):
        raise Refused(f"Windows did not recycle it (code {code})")
    if bin_usage(path)[1] <= before:
        raise RuntimeError("item left its folder but the Recycle Bin count did not grow; stopping")
    return "Recycle Bin"


# ---------------------------------------------------------------- checks

def is_empty_folder(p):
    return all(c.is_os_file(f) for _, _, files in os.walk(p) for f in files)


def order(items):
    """Trash files while their 'keep' copies are still in place, then move deepest
    items first, then trash folders those moves emptied."""
    def key(i):
        folder = os.path.isdir(i["source"])
        stage = 1 if i["action"] == "move" else (2 if folder else 0)
        return stage, -len(Path(i["source"]).parts)
    return sorted(items, key=key)


def check(items, cfg):
    """{index: problem} for every item that breaks a rule. Reads only."""
    bad = {}
    roots = [*cfg["inboxes"], cfg["review"]]
    places = [*roots, cfg["archive"]]
    sources = {c.norm(i["source"]) for i in items if "source" in i}
    trashed = {c.norm(i["source"]) for i in items if i.get("action") == "trash"}
    dests, seen = set(), set()
    pairs = {}
    for parent in {str(Path(i["source"]).parent) for i in items if "source" in i}:
        for a, b in c.webpage_pairs(parent):
            pairs[c.norm(a)], pairs[c.norm(b)] = c.norm(b), c.norm(a)
    by_source = {c.norm(i["source"]): i for i in items if "source" in i}

    for n, i in enumerate(items):
        try:
            if i.get("action") not in ("move", "trash") or not i.get("source"):
                raise Refused("needs an action (move/trash) and a source")
            src = Path(i["source"])
            key = c.norm(src)
            if key in seen:
                raise Refused("listed twice")
            seen.add(key)
            if not src.is_absolute() or not os.path.lexists(src):
                raise Refused("source does not exist")
            st = os.lstat(src)
            if c.is_link(st):
                raise Refused("source is a link")
            if key in {c.norm(p) for p in places} or not any(c.is_within(src, r) for r in roots):
                raise Refused("source is not inside an inbox")
            mate = pairs.get(key)
            if mate:
                other = by_source.get(mate)
                if not other or other.get("action") != i["action"]:
                    raise Refused("webpage pair: the .html and its _files folder must go together")
            if i["action"] == "move":
                check_move(i, src, places, cfg, mate and by_source[mate])
                d = c.norm(i["destination"])
                if d in dests:
                    raise Refused("two items share this destination")
                dests.add(d)
            else:
                check_trash(i, src, st, trashed, sources)
        except (Refused, OSError) as exc:
            bad[n] = str(exc)
    return bad


def check_move(i, src, places, cfg, mate):
    if not i.get("destination"):
        raise Refused("move needs a destination")
    dst = Path(i["destination"])
    if not dst.is_absolute() or ".." in dst.parts or not any(c.is_within(dst, p) for p in places):
        raise Refused("destination is outside the inboxes and archive")
    if os.path.lexists(dst):
        raise Refused("destination already exists")
    if src.is_dir() and c.is_within(dst, src):
        raise Refused("destination is inside the source")
    inner = [len(str(p)) - len(str(src)) for p, _ in c.walk(src, prune=False)] if src.is_dir() else []
    longest = len(str(dst)) + max(inner, default=0)
    if longest >= 260:
        raise Refused(f"would create a {longest}-character path; many Windows apps stop at 259")
    parts = dst.parent.parts if src.is_file() else dst.parts
    if any(a.lower() == b.lower() for a, b in zip(parts, parts[1:])):
        raise Refused("nested duplicate folder in destination")
    if c.is_security(src.name) and not c.is_within(dst, cfg["review"]):
        raise Refused("security files may only move to _Review")
    if mate is not None and (dst.name != src.name or
                             c.norm(dst.parent) != c.norm(Path(mate.get("destination", "")).parent)):
        raise Refused("webpage pair must keep its names and stay in one folder")


def check_trash(i, src, st, trashed, sources):
    verify, tier = i.get("verify", "none"), i.get("tier")
    if c.is_security(src.name):
        raise Refused("security files are never trashed by this tool")
    if tier not in (1, 2):
        raise Refused("trash needs tier 1 or 2")
    if src.is_dir():
        left = [p for p, _ in c.walk(src, prune=False) if not c.is_os_file(p.name) and c.norm(p) not in sources]
        if left:
            raise Refused(f"folder is not empty ({len(left)} file(s) not covered by the plan)")
        return
    if c.is_cloud_only(st):
        raise Refused("cloud-only file: the local Recycle Bin cannot hold it")
    if src.suffix.lower() in c.INSTALLER_EXT:
        running = c.running_images()
        if running is None or src.name.lower() in running:
            raise Refused("program is running, or that could not be determined")
    if verify in ("exact", "content"):
        keep = i.get("keep")
        if not keep or not Path(keep).is_file():
            raise Refused("the copy to keep does not exist")
        if c.norm(keep) in trashed or os.path.samefile(keep, src):
            raise Refused("the copy to keep is itself being trashed")
        kst = os.lstat(keep)
        if c.is_cloud_only(kst):
            raise Refused("the copy to keep is cloud-only and cannot be verified")
        if verify == "exact":
            if kst.st_size != st.st_size or c.sha256(keep) != c.sha256(src):
                raise Refused("not identical to the copy being kept")
        else:
            same, why = c.content_equal(src, keep)
            if same is not True:
                raise Refused(f"content match not confirmed: {why}")
    elif verify == "zip":
        index = {}
        for p, pst in c.walk(src.parent):
            index.setdefault((p.name.lower(), pst.st_size), []).append(p)
        z = c.verify_zip(src, index)
        if z["status"] != "extracted":
            raise Refused(f"zip is {z['status']} ({z['matched']}/{z['total']} verified)")
        if any(c.norm(f) in trashed for f in z["files"]):
            raise Refused("its extracted files are also being trashed")
    elif verify == "installer":
        hit = scan.check_installer(src, c.installed_apps(), c.last_used(), c.running_images())
        if hit["status"] != "installed":  # the installer itself running was ruled out above
            raise Refused(f"not confirmed as installed at this version or newer ({hit['status']})")
    elif verify == "none":
        if tier != 2 or not i.get("note"):
            raise Refused("unverified trash must be tier 2 with a note saying why")
    else:
        raise Refused(f"unknown verify '{verify}'")


# ---------------------------------------------------------------- run

def move(src, dst):
    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(dst):
        raise Refused("destination already exists")
    if os.stat(src).st_dev == os.stat(dst.parent).st_dev:
        os.rename(src, dst)  # on Windows this fails rather than overwrites
        return "moved"
    if src.is_dir():
        raise Refused("folder moves between drives are not supported; move its files instead")
    with open(src, "rb") as a, open(dst, "xb") as b:  # "x": fail if it appeared meanwhile
        shutil.copyfileobj(a, b, c.CHUNK)
        b.flush()
        os.fsync(b.fileno())
    shutil.copystat(src, dst)
    if c.sha256(src) != c.sha256(dst):
        raise RuntimeError(f"copy to {dst} does not match; original left in place")
    recycle(src)
    return "copied across drives, verified, original recycled"


def apply(items, cfg, trash=recycle, out=print):
    """Execute checked items. Returns (manifest path, ok)."""
    folder = cfg["state_dir"] / "manifests"
    folder.mkdir(parents=True, exist_ok=True)
    manifest = folder / f"{dt.datetime.now():%Y-%m-%d_%H%M%S_%f}.tsv"
    before = after = failures = 0
    with open(manifest, "x", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter="\t")

        def log(*row):
            w.writerow(row)
            f.flush()
            os.fsync(f.fileno())
        log("action", "source", "destination", "note")
        for i in order(items):
            src, dst = i["source"], i.get("destination", "")
            try:
                # Re-check: files may have changed since the dry run.
                size = c.tree_size(src)
                if i["action"] == "move":
                    note = move(src, dst)
                    landed = c.tree_size(dst)
                    log("move", src, dst, f"{note}; {size} bytes; {i.get('note', '')}")
                else:
                    if os.path.isdir(src):
                        if not is_empty_folder(src):
                            raise Refused("folder is not empty")
                    else:
                        check_trash(i, Path(src), os.lstat(src),
                                    {c.norm(x["source"]) for x in items if x["action"] == "trash"}, set())
                    real = trash is recycle and c.WINDOWS
                    held = bin_usage(src)[0] if real else 0
                    dst = trash(src)
                    landed = bin_usage(src)[0] - held if real else size
                    if os.path.lexists(src):
                        raise RuntimeError("source is still there after trashing")
                    log("trash", src, dst, f"tier {i['tier']}; verify {i.get('verify', 'none')}; {size} bytes; "
                                           f"kept {i.get('keep', '-')}; {i.get('note', '')}")
                before += size
                after += landed
                out(f"ok    {i['action']:5} {src}" + (f"  ->  {dst}" if dst else ""))
            except (Refused, OSError) as exc:
                failures += 1
                log("skipped", src, dst, str(exc))
                out(f"SKIP  {src}: {exc}")
            except RuntimeError as exc:
                log("STOPPED", src, dst, str(exc))
                out(f"STOP  {src}: {exc}")
                return manifest, False
        match = before == after
        log("total", "", "", f"bytes before {before}, after {after}, {'MATCH' if match else 'MISMATCH'}")
    out(f"\nBytes before {before:,}, after {after:,}: {'match' if match else 'MISMATCH, check the manifest'}")
    out(f"Skipped: {failures}. Manifest: {manifest}")
    return manifest, match and not failures


def undo_items(manifest):
    with open(manifest, newline="", encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f, delimiter="\t") if r["action"] == "move"]
    return [(r["destination"], r["source"]) for r in reversed(rows)]


def code_for(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:8]


def main(argv=None):
    ap = argparse.ArgumentParser(description="Run an approved cleanup plan (dry run by default)")
    ap.add_argument("plan", nargs="?")
    ap.add_argument("--undo", metavar="MANIFEST")
    ap.add_argument("--apply", metavar="CODE")
    ap.add_argument("--config")
    a = ap.parse_args(argv)
    if bool(a.plan) == bool(a.undo):
        ap.error("give a plan file or --undo MANIFEST")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if a.undo:
        items = undo_items(a.undo)
        code = code_for(items)
        for now, orig in items:
            print(f"{now}  ->  {orig}")
        if a.apply != code:
            print(f"\nPreview only. To move these {len(items)} item(s) back: --apply {code}\n"
                  "Trashed items are restored from the Recycle Bin, not from here.")
            return 0 if not a.apply else 2
        failed = 0
        for now, orig in items:
            try:
                move(now, orig)
            except (Refused, OSError, RuntimeError) as exc:
                failed += 1
                print(f"SKIP  {now}: {exc}")
        print(f"Moved back {len(items) - failed}, skipped {failed}.")
        return 1 if failed else 0

    cfg = c.load_config(a.config)
    items = json.loads(Path(a.plan).read_text(encoding="utf-8"))["items"]
    bad = check(items, cfg)
    code = code_for(items)
    for n, i in enumerate(items):
        what = f"{i.get('action', '?'):5} {i.get('source', '?')}" + (
            f"  ->  {i['destination']}" if i.get("destination") else "")
        print(f"{'REFUSED' if n in bad else 'ok':8}{what}" + (f"\n        {bad[n]}" if n in bad else ""))
    if bad:
        print(f"\n{len(bad)} item(s) refused. Fix the plan; nothing was changed.")
        return 2
    if not a.apply:
        print(f"\nDry run: nothing was changed. Approval code for this exact plan: {code}")
        return 0
    if a.apply != code:
        print("\nThe plan changed since that code was issued. Nothing was changed; review it again.")
        return 2
    return 0 if apply(items, cfg)[1] else 1


if __name__ == "__main__":
    sys.exit(main())
