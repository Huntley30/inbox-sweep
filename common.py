"""Shared, side-effect-free helpers for the scanner and the executor."""
import ctypes
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path, PurePosixPath

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
WINDOWS = os.name == "nt"

CHUNK = 1024 * 1024
OS_FILES = {"desktop.ini", "thumbs.db", ".ds_store", ".localized"}
SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
             "site-packages", ".tox", ".idea", ".vs"}
INSTALLER_EXT = {".exe", ".msi", ".msix", ".appx", ".msixbundle", ".appxbundle"}
PARTIAL_EXT = {".crdownload", ".part", ".partial", ".download", ".opdownload"}
SECURITY_EXT = {".pem", ".key", ".pfx", ".p12", ".ppk", ".kdbx", ".kdb", ".jks", ".keystore",
                ".ovpn", ".gpg", ".pgp", ".asc", ".cer", ".crt", ".der", ".keychain",
                ".keychain-db", ".1pux", ".agilekeychain"}
SECURITY_NAME = re.compile(r"^(id_(rsa|dsa|ecdsa|ed25519)|\.env(\..+)?|.*(recovery|backup)[ _-]?(codes?|key).*"
                           r"|.*passwords?\.(csv|txt|xlsx?|json))$", re.I)
KNOWN_EXT = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".xlsm", ".xlsb", ".ppt", ".pptx", ".csv",
             ".txt", ".zip", ".jpg", ".jpeg", ".png", ".gif", ".mp3", ".mp4", ".log", ".exe",
             ".msi", ".html", ".htm", ".json", ".heic", ".epub"}

# Windows file attributes / reparse tags
ATTR_OFFLINE, ATTR_RECALL_OPEN, ATTR_RECALL_DATA = 0x1000, 0x40000, 0x400000
TAG_MOUNT_POINT, TAG_SYMLINK = 0xA0000003, 0xA000000C


# ---------------------------------------------------------------- config

def known_folder(name):
    """Real Downloads/Documents/Desktop path, honouring OneDrive redirection."""
    if WINDOWS:
        import winreg
        value = {"Documents": "Personal", "Desktop": "Desktop",
                 "Downloads": "{374DE290-123F-4565-9164-39C4925E467B}"}[name]
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as k:
                return Path(os.path.expandvars(winreg.QueryValueEx(k, value)[0]))
        except OSError:
            pass
    return Path.home() / name


def expand(p):
    if p in ("Downloads", "Documents", "Desktop"):
        return known_folder(p)
    return Path(os.path.expandvars(os.path.expanduser(str(p))))


def load_config(path=None):
    path = Path(path) if path else HERE / "config.local.json"
    if not path.exists():
        path = HERE / "config.example.json"
    cfg = json.loads(path.read_text(encoding="utf-8"))
    cfg["inboxes"] = [expand(p) for p in cfg.get("inboxes", ["Downloads"])]
    cfg["archive"] = expand(cfg.get("archive", "Documents"))
    cfg["review"] = expand(cfg["review"]) if cfg.get("review") else cfg["inboxes"][0] / "_Review"
    cfg["state_dir"] = expand(cfg.get("state_dir", "~/.inbox-sweep"))
    return cfg


# ---------------------------------------------------------------- files

def norm(p):
    return os.path.normcase(os.path.abspath(p))


def is_within(child, parent):
    c, p = norm(child), norm(parent)
    return c == p or c.startswith(p.rstrip("\\/") + os.sep)


def is_link(st):
    """True for symlinks and junctions. OneDrive placeholders are NOT links."""
    import stat
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) in (TAG_MOUNT_POINT, TAG_SYMLINK)


def is_cloud_only(st):
    """Reading such a file would make OneDrive download it, so we never do."""
    return bool(getattr(st, "st_file_attributes", 0) & (ATTR_OFFLINE | ATTR_RECALL_OPEN | ATTR_RECALL_DATA))


def is_os_file(name):
    # "~$" = Office lock file, "._" = macOS stub left behind by zips and USB drives
    return name.lower() in OS_FILES or name.startswith(("~$", "._"))


def is_security(name):
    return Path(name).suffix.lower() in SECURITY_EXT or bool(SECURITY_NAME.match(name))


def webpage_pairs(folder):
    """[(page.html, page_files)] saved-webpage pairs directly inside folder."""
    try:
        names = {e.name.lower(): e for e in os.scandir(folder)}
    except OSError:
        return []
    out = []
    for low, e in names.items():
        stem, ext = os.path.splitext(low)
        if ext in (".html", ".htm") and e.is_file(follow_symlinks=False):
            mate = names.get(stem + "_files")
            if mate and mate.is_dir(follow_symlinks=False):
                out.append((Path(e.path), Path(mate.path)))
    return out


def is_orphan_assets(folder):
    """A saved page's *_files folder whose .html is gone. Needs web files inside,
    so an ordinary folder that happens to be called 'tax_files' still gets scanned."""
    if not str(folder).lower().endswith("_files"):
        return False
    try:
        return any(e.name.lower().endswith((".js", ".css", ".download")) for e in os.scandir(folder))
    except OSError:
        return False


def walk(root, errors=None, prune=True):
    """Yield (Path, lstat) for files. With prune, skip OS files, dependency/VCS
    folders, app bundles and webpage asset folders. Links are never followed."""
    assets = {norm(d) for _, d in webpage_pairs(root)} if prune else set()
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name.lower())
    except OSError as exc:
        if errors is not None:
            errors.append(f"{root}: {exc.strerror or exc}")
        return
    for e in entries:
        try:
            st = os.lstat(e.path)
        except OSError as exc:
            if errors is not None:
                errors.append(f"{e.path}: {exc.strerror or exc}")
            continue
        if is_link(st):
            continue
        if e.is_dir(follow_symlinks=False):
            low = e.name.lower()
            if prune and (low in SKIP_DIRS or low.endswith(".app") or norm(e.path) in assets
                          or is_orphan_assets(e.path)):
                continue
            yield from walk(e.path, errors, prune)
        elif not (prune and is_os_file(e.name)):
            yield Path(e.path), st


def tree_size(path):
    path = Path(path)
    if path.is_dir():
        return sum(st.st_size for _, st in walk(path, prune=False))
    return os.lstat(path).st_size


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(CHUNK):
            h.update(block)
    return h.hexdigest()


def quick_hash(path, size):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        h.update(f.read(65536))
        if size > 131072:
            f.seek(-65536, os.SEEK_END)
            h.update(f.read(65536))
    return h.hexdigest()


# ---------------------------------------------------------------- zips

def safe_member(name):
    """Relative Path for a zip member, or None if it could escape its folder."""
    name = name.replace("\\", "/")
    p = PurePosixPath(name)
    if not name or p.is_absolute() or ".." in p.parts or re.match(r"^[A-Za-z]:", name) or "\0" in name:
        return None
    return Path(*p.parts) if p.parts else None


def verify_zip(zpath, index=None, max_bytes=20 * 1024 ** 3):
    """Compare every member by SHA-256 with files already on disk. Extracts nothing.
    index: optional {(lower name, size): [paths]} of other inbox files.
    Returns dict(status, matched, total, note)."""
    zpath = Path(zpath)
    r = {"status": "unextracted", "matched": 0, "total": 0, "note": "", "files": []}
    try:
        with zipfile.ZipFile(zpath) as z:
            members = [m for m in z.infolist() if not m.is_dir()
                       and not m.filename.startswith("__MACOSX/")
                       and not is_os_file(PurePosixPath(m.filename).name)]
            r["total"] = len(members)
            if not members:
                return {**r, "status": "empty"}
            if any(safe_member(m.filename) is None for m in members):
                return {**r, "status": "unsafe", "note": "contains path-traversal names"}
            if any(m.flag_bits & 1 for m in members):
                return {**r, "status": "encrypted", "note": "password-protected, cannot verify"}
            if sum(m.file_size for m in members) > max_bytes:
                return {**r, "status": "too-large", "note": "not verified"}
            for m in members:
                rel = safe_member(m.filename)
                cands = [b / rel for b in (zpath.parent / zpath.stem, zpath.parent)
                         if is_within(b / rel, b)]
                cands += (index or {}).get((rel.name.lower(), m.file_size), [])
                good = []
                for c in cands:
                    try:
                        st = os.lstat(c)
                    except OSError:
                        continue
                    if c.is_file() and st.st_size == m.file_size and not is_link(st) and not is_cloud_only(st):
                        good.append(c)
                if not good:
                    continue
                h = hashlib.sha256()
                with z.open(m) as f:
                    while block := f.read(CHUNK):
                        h.update(block)
                want = h.hexdigest()
                hit = next((c for c in good if sha256(c) == want), None)
                if hit:
                    r["matched"] += 1
                    r["files"].append(str(hit))
    except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError, EOFError) as exc:
        return {**r, "status": "unreadable", "note": type(exc).__name__}
    except Exception as exc:  # zlib.error, LZMAError: corrupt data is never "verified"
        return {**r, "status": "unreadable", "note": type(exc).__name__}
    if r["matched"] == r["total"]:
        r["status"] = "extracted"
    elif r["matched"]:
        r["status"] = "partial"
    return r


# ---------------------------------------------------------------- near-duplicates

TIMESTAMP = re.compile(r"\b\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4},?\s+\d{1,2}:\d{2}(:\d{2})?\s*([AP]M)?\b", re.I)


def content_equal(a, b):
    """(True/False/None, reason). None means it could not be checked."""
    a, b = Path(a), Path(b)
    if a.suffix.lower() != b.suffix.lower():
        return None, "different file types"
    ext = a.suffix.lower()
    if ext == ".xlsx":
        try:
            import openpyxl
        except ImportError:
            return None, "openpyxl not installed"
        try:
            def cells(p):
                # Formulas and values both count: either can differ on its own.
                books = [openpyxl.load_workbook(p, data_only=d) for d in (False, True)]
                return [[(ws.title, c.coordinate, c.value) for ws in wb.worksheets
                         for row in ws.iter_rows() for c in row if c.value is not None] for wb in books]
            return cells(a) == cells(b), "cell data compared"
        except Exception as exc:
            return None, f"unreadable ({type(exc).__name__})"
    if ext == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            return None, "pypdf not installed"
        try:
            ra, rb = PdfReader(a), PdfReader(b)
            if len(ra.pages) != len(rb.pages):
                return False, "page counts differ"

            def text(r):
                return " ".join(TIMESTAMP.sub("", " ".join(p.extract_text() or "" for p in r.pages)).split())
            ta, tb = text(ra), text(rb)
            if len(ta) < 40 * len(ra.pages):
                return None, "little text (scan or form), needs a look"
            return ta == tb, "text compared, print timestamps ignored"
        except Exception as exc:
            return None, f"unreadable ({type(exc).__name__})"
    if ext in (".docx", ".pptx"):
        try:
            def parts(p):
                with zipfile.ZipFile(p) as z:
                    return {n: hashlib.sha256(z.read(n)).hexdigest() for n in z.namelist()
                            if not n.startswith("docProps/")}
            return parts(a) == parts(b), "document parts compared"
        except Exception as exc:
            return None, f"unreadable ({type(exc).__name__})"
    return None, "no comparison for this type"


# ---------------------------------------------------------------- installed / running apps

def running_images():
    """Lower-case exe names now running, or None if that cannot be determined."""
    if not WINDOWS:
        return None
    try:
        out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, text=True,
                             errors="replace", timeout=30, check=True,
                             creationflags=subprocess.CREATE_NO_WINDOW).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return {line.split('","')[0].strip('"').lower() for line in out.splitlines() if line.startswith('"')}


def installed_apps():
    """[(name, version)] from the uninstall registry keys."""
    if not WINDOWS:
        return []
    import winreg
    base = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    apps = set()
    for hive, sub in ((winreg.HKEY_LOCAL_MACHINE, base), (winreg.HKEY_CURRENT_USER, base),
                      (winreg.HKEY_LOCAL_MACHINE, base.replace("Software", r"Software\WOW6432Node", 1))):
        try:
            with winreg.OpenKey(hive, sub) as key:
                for i in range(winreg.QueryInfoKey(key)[0]):
                    try:
                        with winreg.OpenKey(key, winreg.EnumKey(key, i)) as k:
                            name = winreg.QueryValueEx(k, "DisplayName")[0]
                            try:
                                ver = winreg.QueryValueEx(k, "DisplayVersion")[0]
                            except OSError:
                                ver = ""
                            apps.add((str(name), str(ver)))
                    except OSError:
                        continue
        except OSError:
            continue
    return sorted(apps)


def last_used():
    """{lower exe name: date} from Explorer's UserAssist record."""
    if not WINDOWS:
        return {}
    import codecs
    import winreg
    out = {}
    base = r"Software\Microsoft\Windows\CurrentVersion\Explorer\UserAssist"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, base) as root:
            for i in range(winreg.QueryInfoKey(root)[0]):
                try:
                    with winreg.OpenKey(root, winreg.EnumKey(root, i) + r"\Count") as k:
                        for j in range(winreg.QueryInfoKey(k)[1]):
                            name, data, _ = winreg.EnumValue(k, j)
                            if not isinstance(data, bytes) or len(data) < 68:
                                continue
                            ft = int.from_bytes(data[60:68], "little")
                            if ft:
                                exe = codecs.decode(name, "rot13").replace("/", "\\").rsplit("\\", 1)[-1].lower()
                                day = (dt.datetime(1601, 1, 1) + dt.timedelta(microseconds=ft // 10)).date()
                                out[exe] = max(day, out.get(exe, day))
                except (OSError, OverflowError):
                    continue
    except OSError:
        pass
    return out


def version_info(path):
    """(product name, version) from an .exe's version resource, or ("", "")."""
    if not WINDOWS:
        return "", ""
    v = ctypes.windll.version
    size = v.GetFileVersionInfoSizeW(str(path), None)
    if not size:
        return "", ""
    buf = ctypes.create_string_buffer(size)
    if not v.GetFileVersionInfoW(str(path), 0, size, buf):
        return "", ""

    def query(sub):
        ptr, n = ctypes.c_void_p(), ctypes.c_uint()
        ok = v.VerQueryValueW(buf, sub, ctypes.byref(ptr), ctypes.byref(n))
        return (ptr.value, n.value) if ok and n.value and ptr.value else (None, 0)

    ptr, n = query("\\VarFileInfo\\Translation")
    if not ptr or n < 4:
        return "", ""
    raw = ctypes.string_at(ptr, 4)
    lang = f"{int.from_bytes(raw[:2], 'little'):04x}{int.from_bytes(raw[2:], 'little'):04x}"

    def text(field):
        p, _ = query(f"\\StringFileInfo\\{lang}\\{field}")
        return ctypes.wstring_at(p).strip() if p else ""
    return text("ProductName"), text("ProductVersion")


def download_host(path):
    """Hostname a file was downloaded from. Never returns the full URL."""
    if not WINDOWS:
        return ""
    from urllib.parse import urlsplit
    try:
        with open(f"{path}:Zone.Identifier", encoding="utf-8", errors="replace") as f:
            text = f.read(16384)
    except OSError:
        return ""
    for field in ("HostUrl", "ReferrerUrl"):
        m = re.search(rf"^{field}=(\S+)", text, re.M)
        if m:
            try:
                host = urlsplit(m.group(1)).hostname
            except ValueError:
                host = None
            if host:
                return host
    return ""
