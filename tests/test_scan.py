import contextlib
import datetime as dt
import io
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import common as c
import scan

NO_APPS = ([], {}, set())


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        self.inbox, self.docs = self.root / "Downloads", self.root / "Documents"
        self.inbox.mkdir()
        self.docs.mkdir()

    def put(self, rel, data=b"x", base=None):
        p = (base or self.inbox) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def zip(self, rel, members):
        p = self.inbox / rel
        with zipfile.ZipFile(p, "w") as z:
            for name, data in members.items():
                z.writestr(name, data)
        return p

    def scan(self, **kw):
        kw.setdefault("apps", NO_APPS)
        return scan.scan([self.inbox], self.docs, **kw)


class Scanner(Base):
    def test_duplicates_in_inbox_and_archive(self):
        a, b = self.put("a.pdf", b"same" * 9), self.put("sub/b.pdf", b"same" * 9)
        d = self.put("Finance/c.pdf", b"same" * 9, self.docs)
        g, = self.scan()["duplicates"]
        self.assertEqual(set(g["inbox"]), {str(a), str(b)})
        self.assertEqual(g["archive"], [str(d)])

    def test_archive_only_duplicates_are_not_reported(self):
        self.put("a", b"same", self.docs), self.put("b", b"same", self.docs)
        self.assertEqual(self.scan()["duplicates"], [])

    def test_only_size_matched_archive_files_are_hashed(self):
        self.put("a.pdf", b"12345")
        self.put("other.pdf", b"123456789", self.docs)
        with mock.patch.object(c, "quick_hash") as q:
            self.scan()
        q.assert_not_called()

    def test_difference_in_the_middle_needs_full_hash(self):
        one = bytearray(300_000)
        two = bytearray(one)
        two[150_000] = 1
        self.put("a.bin", one), self.put("b.bin", two)
        r = self.scan()
        self.assertEqual(r["duplicates"], [])
        self.assertEqual(len(r["watch_same_size"]), 1)

    def test_same_name_in_different_folders(self):
        self.put("a/report.pdf", b"one"), self.put("b/Report.pdf", b"three")
        self.assertEqual(len(self.scan()["watch_same_name"]), 1)

    def test_versions(self):
        self.put("Trip plan.docx", b"1"), self.put("Trip plan v2 (1).docx", b"22")
        self.assertEqual(len(self.scan()["watch_versions"]), 1)

    def test_numbered_series_is_not_versions(self):
        self.put("Statement1.pdf", b"1"), self.put("Statement2.pdf", b"22")
        self.assertEqual(self.scan()["watch_versions"], [])

    def test_macos_stubs_and_orphan_web_assets(self):
        self.put("._a.jpg", b"stub"), self.put("s/._b.jpg", b"stub")
        self.put("Receipt_files/main.js.download", b"js"), self.put("tax_files/a.pdf", b"dup")
        self.put("b.pdf", b"dup")
        r = self.scan()
        self.assertEqual([len(g["inbox"]) for g in r["duplicates"]], [2])
        self.assertEqual(r["flags"]["partial"], [])
        self.assertEqual([Path(p).name for p in r["flags"]["orphan_assets"]], ["Receipt_files"])

    def test_long_sections_are_shortened_with_a_count(self):
        for n in range(30):
            self.put(f"p{n}.part")
        r = self.scan()
        for full, more in ((False, True), (True, False)):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                scan.report(r, full)
            self.assertEqual("5 more" in out.getvalue(), more)

    def test_skips_os_vcs_dependency_and_webpage_assets(self):
        for rel in ("desktop.ini", "a/node_modules/x.js", ".git/x", "Tool.app/x", "page_files/x.js", "keep.js"):
            self.put(rel, b"identical")
        self.put("page.html", b"<html>")
        r = self.scan()
        self.assertEqual(r["duplicates"], [])
        self.assertEqual(r["webpages"], [[str(self.inbox / "page.html"), str(self.inbox / "page_files")]])

    def test_zip_states(self):
        self.zip("full.zip", {"d/a.txt": b"aaa", "b.txt": b"bbbb"})
        self.put("full/d/a.txt", b"aaa"), self.put("full/b.txt", b"bbbb")
        self.zip("part.zip", {"p1.txt": b"11111", "p2.txt": b"222222"})
        self.put("p1.txt", b"11111")
        self.zip("none.zip", {"n.txt": b"nnnnnnn"})
        self.zip("edited.zip", {"e.txt": b"old!"})
        self.put("edited/e.txt", b"new!")
        self.put("bad.zip", b"not a zip")
        got = {Path(z["path"]).name: z["status"] for z in self.scan()["zips"]}
        self.assertEqual(got, {"full.zip": "extracted", "part.zip": "partial", "none.zip": "unextracted",
                               "edited.zip": "unextracted", "bad.zip": "unreadable"})

    def test_zip_traversal_is_flagged_even_when_target_exists(self):
        self.put("evil.txt", b"evil", self.root)
        for name in ("../evil.txt", "/evil.txt", "C:/evil.txt", "..\\evil.txt"):
            self.assertIsNone(c.safe_member(name))
        self.zip("evil.zip", {"../evil.txt": b"evil"})
        self.assertEqual(self.scan()["zips"][0]["status"], "unsafe")

    def test_flags(self):
        self.put("x.crdownload"), self.put("zero.txt", b""), self.put("a.pdf.pdf")
        self.put("Receipt 12.50", b"%PDF-1.4"), self.put("noext", b"hello")
        self.put("server.pem"), self.put("vault.kdbx"), self.put("id_rsa")
        (self.inbox / "hollow" / "inner").mkdir(parents=True)
        f = self.scan()["flags"]
        self.assertEqual([Path(p).name for p in f["partial"]], ["x.crdownload"])
        self.assertEqual([Path(p).name for p in f["zero_byte"]], ["zero.txt"])
        self.assertEqual([Path(p).name for p in f["double_ext"]], ["a.pdf.pdf"])
        self.assertEqual(sorted(Path(p).name for p in f["security"]), ["id_rsa", "server.pem", "vault.kdbx"])
        self.assertEqual([Path(p).name for p in f["empty_folder"]], ["inner"])
        self.assertTrue(any("12.50" in x and "[PDF]" in x for x in f["odd_ext"]))
        self.assertTrue(any("noext" in x and "[text]" in x for x in f["odd_ext"]))

    def test_review_age_and_inventory(self):
        p = self.put("_Review/old.pdf", b"abc")
        then = dt.datetime.now() - dt.timedelta(days=40, hours=1)
        os.utime(p, (then.timestamp(),) * 2)
        r = self.scan()
        self.assertEqual(r["review"][0]["age_days"], 40)
        self.assertEqual((r["inventory"][0]["files"], r["inventory"][0]["size"]), (1, 3))

    def test_installers(self):
        self.put("ZoomInstaller.exe", b"MZ")
        self.put("Mystery.msi", b"??")
        apps = ([("Zoom Workplace", "6.2")], {"zoom.exe": dt.date(2026, 12, 1)}, {"zoom.exe"})
        zoom, mystery = sorted(self.scan(apps=apps)["installers"], key=lambda i: i["path"], reverse=True)
        self.assertEqual((zoom["installed_as"], zoom["last_used"], zoom["running"]),
                         (["Zoom Workplace 6.2"], "2026-12-01", True))
        self.assertEqual((mystery["installed_as"], mystery["running"]), ([], False))
        unknown = self.scan(apps=([], {}, None))["installers"][0]
        self.assertIsNone(unknown["running"])

    def test_installer_versions(self):
        def status(name, have):
            return scan.check_installer(self.put(name, b"MZ"), have, {}, set())["status"]
        self.assertEqual(status("python-3.9.7-amd64.exe", [("Python 3.11.2 (64-bit)", "3.11.2150.0")]), "installed")
        self.assertEqual(status("npp-tool.8.5.4.exe", [("Npp Tool", "8.5.3")]), "version unclear")
        self.assertEqual(status("Thing.exe", [("Thing", "2.0")]), "version unclear")
        self.assertEqual(status("Thing-1.0.exe", [("Other", "2.0")]), "not installed")

    def test_cloud_only_files_are_never_read(self):
        self.assertTrue(c.is_cloud_only(SimpleNamespace(st_file_attributes=0x400000)))
        self.put("a.zip", b"same"), self.put("b.zip", b"same"), self.put("noext", b"same")
        with mock.patch.object(c, "is_cloud_only", return_value=True), \
                mock.patch("builtins.open", side_effect=AssertionError("read a cloud file")):
            r = self.scan()
        self.assertEqual((r["duplicates"], len(r["cloud_only"])), ([], 3))

    def test_metadata_shows_host_only(self):
        p = self.put("a.png", b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + (640).to_bytes(4, "big") + (480).to_bytes(4, "big"))
        self.assertIn("640x480", scan.metadata(p))
        if c.WINDOWS:
            with open(f"{p}:Zone.Identifier", "w") as f:
                f.write("[ZoneTransfer]\nZoneId=3\nHostUrl=https://user:pw@files.example.com/x?token=SECRET\n")
            self.assertEqual(c.download_host(p), "files.example.com")
            self.assertNotIn("SECRET", scan.metadata(p))

    def test_scan_changes_nothing(self):
        self.put("a.pdf", b"1"), self.put("s/a.pdf", b"1"), self.zip("z.zip", {"q": b"1"}), self.put("d.pdf", b"1", self.docs)

        def snap():
            return {str(p): (p.stat().st_size, p.stat().st_mtime_ns) for p in self.root.rglob("*")}
        before = snap()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            scan.report(self.scan())
        self.assertEqual(before, snap())
        self.assertIn("Nothing was changed", out.getvalue())

    def test_missing_folder_is_an_error(self):
        self.assertEqual(len(scan.scan([self.root / "nope"], None, apps=NO_APPS)["errors"]), 1)


if __name__ == "__main__":
    unittest.main()
