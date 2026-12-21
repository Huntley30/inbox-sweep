"""Read-only inbox scanner. Never creates, moves, renames or deletes anything.

  python scan.py                          scan the configured inboxes
  python scan.py --dir D:\\Inbox --dir ...  scan these folders instead
  python scan.py --no-check-against       skip the comparison with Documents
  python scan.py --json                   machine-readable output
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import zlib
from collections import defaultdict
from pathlib import Path

sys.dont_write_bytecode = True
import common as c


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def age_days(ts, now):
    return max(0, (now - dt.datetime.fromtimestamp(ts)).days)


def sniff(path):
    """Best-effort type from magic bytes."""
    with open(path, "rb") as f:
        head = f.read(512)
    for magic, kind in ((b"%PDF", "PDF"), (b"PK\x03\x04", "zip or Office file"), (b"\x89PNG", "PNG image"),
                        (b"\xff\xd8\xff", "JPEG image"), (b"GIF8", "GIF image"), (b"MZ", "Windows program"),
                        (b"\xd0\xcf\x11\xe0", "older Office file"), (b"{\\rtf", "RTF")):
        if head.startswith(magic):
            return kind
    if not head:
        return "empty"
    if b"\0" not in head:
        return "HTML" if b"<html" in head.lower() else "text"
    return "unknown binary"


def pdf_pages(path):
    if os.path.getsize(path) > 100 * 1024 * 1024:
        return None
    data = Path(path).read_bytes()
    page = re.compile(rb"/Type\s*/Page(?![A-Za-z])")
    count = len(page.findall(data))
    for m in re.finditer(rb"/ObjStm.{0,300}?stream\r?\n", data, re.S):
        try:
            count += len(page.findall(zlib.decompressobj().decompress(data[m.end():], 20_000_000)))
        except zlib.error:
            pass
    return count or None


def image_size(path):
    with open(path, "rb") as f:
        head = f.read(26)
        if head.startswith(b"\x89PNG"):
            return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
        if head.startswith(b"GIF8"):
            return int.from_bytes(head[6:8], "little"), int.from_bytes(head[8:10], "little")
        if head.startswith(b"\xff\xd8"):
            f.seek(2)
            while (b := f.read(1)):
                if b != b"\xff":
                    continue
                while (m := f.read(1)) == b"\xff":
                    pass
                if not m:
                    return None
                if 0xC0 <= m[0] <= 0xCF and m[0] not in (0xC4, 0xC8, 0xCC):
                    f.read(3)
                    h, w = int.from_bytes(f.read(2), "big"), int.from_bytes(f.read(2), "big")
                    return w, h
                n = int.from_bytes(f.read(2), "big")
                if n < 2:
                    return None
                f.seek(n - 2, 1)
    return None


def metadata(path):
    bits, ext = [], path.suffix.lower()
    try:
        if ext == ".pdf" and (n := pdf_pages(path)):
            bits.append(f"{n} page{'s' * (n != 1)}")
        elif ext in (".png", ".jpg", ".jpeg", ".gif") and (wh := image_size(path)):
            bits.append(f"{wh[0]}x{wh[1]}")
        elif ext in (".docx", ".xlsx", ".pptx"):
            import zipfile
            with zipfile.ZipFile(path) as z:
                xml = z.read("docProps/core.xml")[:100_000].decode("utf-8", "replace")
            m = re.search(r"<dc:title>([^<]+)</dc:title>", xml)
            if m:
                bits.append("title: " + re.sub(r"\d{4,}", "####", m.group(1))[:60])
    except Exception:
        pass  # metadata is a bonus; a malformed file must not stop the scan
    if host := c.download_host(path):
        bits.append("from " + host)
    return ", ".join(bits)


def find_duplicates(inbox, archive):
    """size -> quick hash -> SHA-256. Returns (exact groups, same-size-different, cloud-only)."""
    sizes = defaultdict(list)
    seen, inodes = set(), set()
    for where, files in (("inbox", inbox), ("archive", archive)):
        for p, st in files:
            if st.st_size == 0 or c.norm(p) in seen:
                continue
            seen.add(c.norm(p))
            if st.st_ino:
                if (st.st_dev, st.st_ino) in inodes:
                    continue  # hard link: one file, two names
                inodes.add((st.st_dev, st.st_ino))
            sizes[st.st_size].append((where, p, st))
    exact, differ, cloud = [], [], []
    for size, items in sizes.items():
        if len(items) < 2 or not any(w == "inbox" for w, _, _ in items):
            continue
        cloud += [str(p) for _, p, st in items if c.is_cloud_only(st)]
        local = [(w, p) for w, p, st in items if not c.is_cloud_only(st)]
        by_quick = defaultdict(list)
        for w, p in local:
            try:
                by_quick[c.quick_hash(p, size)].append((w, p))
            except OSError:
                continue
        by_full = defaultdict(list)
        for q, group in by_quick.items():
            if len(group) == 1:
                by_full[q].append(group[0])
                continue
            for w, p in group:
                try:
                    by_full[c.sha256(p)].append((w, p))
                except OSError:
                    continue
        for group in by_full.values():
            if len(group) > 1 and any(w == "inbox" for w, _ in group):
                exact.append({"size": size, "inbox": [str(p) for w, p in group if w == "inbox"],
                              "archive": [str(p) for w, p in group if w == "archive"]})
        # Tiny files collide on size by chance, so only list plausible ones.
        reps = [g[0] for g in by_full.values()]
        exts = {p.suffix.lower() for _, p in reps}
        if len(reps) > 1 and size >= 1024 and len(exts) == 1 and any(w == "inbox" for w, _ in reps):
            differ.append({"size": size, "files": [str(p) for _, p in reps]})
    return exact, differ, cloud


def version_key(name):
    """'Report (1).pdf', 'Report v2.pdf', 'Report - Copy.pdf' share one key."""
    stem, ext = os.path.splitext(name.lower())
    stem = re.sub(r"\(version \d+\)|\(\d+\)|\bcopy\b|\bfinal\b|\bv\d+\b", " ", stem.replace("_", " "))
    stem = re.sub(r"\.(xls[xbm]?|docx?|pdf)$", "", stem.strip())
    # Other digits stay: "Statement 1" and "Statement 2" are a series, not versions.
    return re.sub(r"\W+", " ", stem).strip(), ext


def words(s):
    drop = {"setup", "eng", "amd", "arm", "installer", "install", "win", "windows", "x64", "x86", "amd64", "arm64", "bit",
            "the", "for", "and", "inc", "app", "exe", "msi", "user", "update", "microsoft", "latest", "full"}
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s)
    return {w for w in re.findall(r"[a-z]{3,}", s.lower())} - drop


def version_tuple(s):
    """First dotted version in s as ints: 'npp.8.5.2.Installer' -> (8, 5, 2)."""
    m = re.search(r"\d+(?:\.\d+)+", s or "")
    return tuple(int(x) for x in m.group().split(".")) if m else ()


def check_installer(path, installed, used, running):
    """status is 'installed' only when a matching app has the same or a newer version."""
    name, ver = c.version_info(path) if path.suffix.lower() == ".exe" else ("", "")
    if "operating system" in name.lower():  # self-extractors carry Windows' own version info
        name = ver = ""
    want = words(name) or words(path.stem)
    hits = [(n, v) for n, v in installed if want and want <= words(n)]
    mine = version_tuple(path.stem) or version_tuple(ver)
    current = [h for h in hits if mine and version_tuple(h[1]) >= mine]
    status = "installed" if current else ("version unclear" if hits else "not installed")
    # A shared vendor word is weak evidence, so running/last-used need every word.
    related = [e for e in used if want and want <= words(os.path.splitext(e)[0])]
    active = any(e == path.name.lower() or (want and want <= words(os.path.splitext(e)[0])) for e in running or ())
    return {"path": str(path), "product": name, "version": ".".join(map(str, mine)) or ver, "status": status,
            "installed_as": [f"{n} {v}".strip() for n, v in (current or hits)[:2]],
            "last_used": str(max((used[e] for e in related), default="") or ""),
            "running": None if running is None else active}


def scan(dirs, archive=None, now=None, apps=None):
    """Pure read. apps=(installed, last_used, running) can be injected by tests."""
    now = now or dt.datetime.now()
    r = {"inventory": [], "review": [], "duplicates": [], "zips": [], "installers": [], "webpages": [],
         "watch_same_size": [], "watch_same_name": [], "watch_versions": [], "cloud_only": [], "errors": [],
         "flags": {k: [] for k in ("partial", "zero_byte", "empty_folder", "double_ext", "odd_ext", "security", "orphan_assets")}}
    errors, inbox = r["errors"], []
    for d in map(Path, dirs):
        if not d.is_dir():
            errors.append(f"{d}: not a folder")
            continue
        inbox += list(c.walk(d, errors))
        for e in sorted(os.scandir(d), key=lambda e: e.name.lower()):
            st = os.lstat(e.path)
            if c.is_os_file(e.name):
                continue
            folder = e.is_dir(follow_symlinks=False) and not c.is_link(st)
            files = list(c.walk(e.path, errors, prune=False)) if folder else []
            p = Path(e.path)
            quiet = folder or c.is_security(e.name) or c.is_link(st) or c.is_cloud_only(st)
            r["inventory"].append({
                "path": e.path, "folder": folder,
                "size": sum(s.st_size for _, s in files) if folder else st.st_size,
                "modified": dt.date.fromtimestamp(st.st_mtime).isoformat(), "age_days": age_days(st.st_mtime, now),
                "files": sum(not c.is_os_file(f.name) and not f.name.startswith(".") for f, _ in files)
                if folder else None,
                "meta": "" if quiet else metadata(p)})
            if folder and e.name.lower() == "_review":
                for x in sorted(os.scandir(e.path), key=lambda x: x.name.lower()):
                    if not c.is_os_file(x.name):
                        r["review"].append({"path": x.path, "age_days": age_days(os.lstat(x.path).st_mtime, now)})
        for root, subdirs, files in os.walk(d):
            keep = []
            for s in subdirs:
                full = os.path.join(root, s)
                if c.is_orphan_assets(full) and not any(
                        f.lower().startswith(s[:-6].lower() + ".htm") for f in files):
                    r["flags"]["orphan_assets"].append(full)
                try:
                    if s.lower() not in c.SKIP_DIRS and not c.is_link(os.lstat(full)):
                        keep.append(s)
                except OSError:
                    continue
            if Path(root) != d and not subdirs and all(c.is_os_file(f) for f in files):
                r["flags"]["empty_folder"].append(root)
            subdirs[:] = keep
            r["webpages"] += [[str(a), str(b)] for a, b in c.webpage_pairs(root)]

    # de-duplicate when one --dir contains another
    inbox = list({c.norm(p): (p, st) for p, st in inbox}.values())
    known = {c.norm(p) for p, _ in inbox}
    archived = [(p, st) for p, st in c.walk(archive, errors) if c.norm(p) not in known] if archive else []

    r["duplicates"], r["watch_same_size"], cloud = find_duplicates(inbox, archived)
    r["cloud_only"] = sorted(set(cloud) | {str(p) for p, st in inbox if c.is_cloud_only(st)})

    dup_paths = {c.norm(x) for g in r["duplicates"] for x in g["inbox"] + g["archive"]}
    names, versions, index = defaultdict(list), defaultdict(list), defaultdict(list)
    for p, st in inbox:
        names[p.name.lower()].append(p)
        versions[version_key(p.name)].append(p)
        index[(p.name.lower(), st.st_size)].append(p)
    for p, _ in archived:
        if p.name.lower() in names:
            names[p.name.lower()].append(p)
        if version_key(p.name) in versions:
            versions[version_key(p.name)].append(p)
    r["watch_same_name"] = [[str(p) for p in g] for g in names.values()
                            if len(g) > 1 and not all(c.norm(p) in dup_paths for p in g)]
    r["watch_versions"] = [[str(p) for p in g] for (stem, _), g in versions.items()
                           if len(stem) > 3 and len({p.name.lower() for p in g}) > 1
                           and not all(c.norm(p) in dup_paths for p in g)]

    installers = [(p, st) for p, st in inbox if p.suffix.lower() in c.INSTALLER_EXT]
    if installers:
        installed, used, running = apps or (c.installed_apps(), c.last_used(), c.running_images())
        r["installers"] = [check_installer(p, installed, used, running)
                           for p, st in installers if not c.is_cloud_only(st)]

    flags = r["flags"]
    for p, st in inbox:
        ext, inner = p.suffix.lower(), Path(p.stem).suffix.lower()
        if c.is_security(p.name):
            flags["security"].append(str(p))
            continue
        if ext in c.PARTIAL_EXT:
            flags["partial"].append(str(p))
        if st.st_size == 0:
            flags["zero_byte"].append(str(p))
        if inner and ext in c.KNOWN_EXT and inner in c.KNOWN_EXT:
            flags["double_ext"].append(str(p))
        if (not ext or ext[1:].isdigit()) and not p.name.startswith("."):
            kind = "cloud-only, not read" if c.is_cloud_only(st) else ""
            if not kind:
                try:
                    kind = sniff(p)
                except OSError:
                    kind = "unreadable"
            flags["odd_ext"].append(f"{p}  [{kind}]")
        if ext == ".zip" and not c.is_cloud_only(st):
            z = c.verify_zip(p, index)
            r["zips"].append({"path": str(p), **{k: z[k] for k in ("status", "matched", "total", "note")}})
    return r


def shorten(text):
    for name in ("Downloads", "Desktop", "Documents"):
        text = text.replace(str(c.known_folder(name)) + os.sep, name + os.sep)
    return text


def report(r, full=False):
    limit = 10 ** 9 if full else 25

    def section(title, rows, total=None):
        if rows:
            print(f"\n== {title} ({len(rows) if total is None else total})")
            for row in rows[:limit]:
                print("  " + shorten(row))
            if len(rows) > limit:
                print(f"  ... {len(rows) - limit} more (--full shows all)")

    def join(paths, n=4):
        n = len(paths) if full else n
        return " | ".join(paths[:n]) + (f" | +{len(paths) - n} more" if len(paths) > n else "")

    print("\n== Inventory")
    for i in r["inventory"]:
        print(shorten(f"  {human(i['size']):>9}  {i['modified']}  {i['age_days']:>5}d  {i['path']}"
                      + (f"\\  ({i['files']} files)" if i["folder"] else "")
                      + (f"  [{i['meta']}]" if i["meta"] else "")))
    section("Waiting in _Review", [f"{i['age_days']}d  {i['path']}" for i in r["review"]])

    # Biggest savings first; icon-sized duplicates only get a count.
    def spare(g):
        return g["size"] * (len(g["inbox"]) + len(g["archive"]) - 1)
    big = sorted((g for g in r["duplicates"] if full or g["size"] >= 1024), key=spare, reverse=True)
    section("Exact duplicates, SHA-256", [
        f"{human(g['size'])} each: " + join(g["inbox"])
        + (f"\n      already in archive: {join(g['archive'])}" if g["archive"] else "") for g in big],
        len(r["duplicates"]))
    if len(big) < len(r["duplicates"]):
        print(f"  plus {len(r['duplicates']) - len(big)} group(s) of files under 1 KB")
    section("Zips", [f"{z['status'].upper()} {z['matched']}/{z['total']}  {z['path']}"
                     + (f"  ({z['note']})" if z["note"] else "") for z in r["zips"]])
    section("Installers (file age alone never means safe to remove)", [
        f"{i['path']}\n      {i['status'].upper()}: installer {i['version'] or '?'}, "
        f"system has {'; '.join(i['installed_as']) or 'no match'} | app last used: {i['last_used'] or 'unknown'}"
        f" | app running: { {True: 'YES', False: 'no', None: 'unknown'}[i['running']] }" for i in r["installers"]])
    section("Saved webpages: keep each pair together, never rename", [" + ".join(p) for p in r["webpages"]])
    section("Watch: same size and type, different content",
            [f"{human(g['size'])}: " + join(g["files"]) for g in r["watch_same_size"]])
    section("Watch: same name in different folders", [join(g) for g in r["watch_same_name"]])
    section("Watch: looks like versions of one file", [join(g) for g in r["watch_versions"]])
    for key, title in (("partial", "Partial downloads"), ("zero_byte", "Zero-byte files"),
                       ("empty_folder", "Empty folders"), ("double_ext", "Double extensions"),
                       ("odd_ext", "Missing or numeric extension"),
                       ("orphan_assets", "Saved-webpage folders without a page beside them (not scanned: look inside, they can hold real documents)"),
                       ("security", "SECURITY FILES: do not open, keep in _Review")):
        section(title, r["flags"][key])
    section("Cloud-only (not read, so OneDrive downloads nothing)", r["cloud_only"])
    section("Could not read", r["errors"])
    print("\nRead-only scan finished. Nothing was changed.")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Read-only inbox scanner")
    ap.add_argument("--dir", action="append", help="folder to scan, repeatable")
    ap.add_argument("--check-against", help="archive folder to compare with")
    ap.add_argument("--no-check-against", action="store_true")
    ap.add_argument("--config")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--full", action="store_true", help="do not shorten long sections")
    a = ap.parse_args(argv)
    cfg = c.load_config(a.config)
    archive = None if a.no_check_against else (c.expand(a.check_against) if a.check_against else cfg["archive"])
    r = scan([c.expand(d) for d in a.dir] if a.dir else cfg["inboxes"], archive)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(json.dumps(r, indent=1)) if a.json else report(r, a.full)
    return 1 if r["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
