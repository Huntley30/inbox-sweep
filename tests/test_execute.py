import contextlib
import io
import json
import os
import zipfile
from pathlib import Path
from unittest import mock

from test_scan import Base, c
import execute as x


class Executor(Base):
    def setUp(self):
        super().setUp()
        self.cfg = {"inboxes": [self.inbox], "archive": self.docs, "review": self.inbox / "_Review",
                    "state_dir": self.root / "state"}
        self.bin = self.root / "bin"
        self.bin.mkdir()

    def fake_trash(self, p):
        target = self.bin / f"{len(list(self.bin.iterdir()))}_{Path(p).name}"
        os.rename(p, target)
        return str(target)

    def mv(self, src, rel, **kw):
        return {"action": "move", "source": str(src), "destination": str(self.docs / rel), **kw}

    def rm(self, src, verify="none", tier=2, **kw):
        return {"action": "trash", "tier": tier, "source": str(src), "verify": verify, "note": "n",
                **{k: str(v) for k, v in kw.items()}}

    def problem(self, *items):
        return x.check(list(items), self.cfg)

    def run_plan(self, *items):
        self.assertEqual(self.problem(*items), {})
        return x.apply(list(items), self.cfg, trash=self.fake_trash, out=lambda s: None)

    def test_move_trash_manifest_and_bytes(self):
        a, b = self.put("a.pdf", b"same"), self.put("b.pdf", b"same")
        manifest, ok = self.run_plan(self.mv(a, "Finance/a.pdf"), self.rm(b, "exact", 1, keep=a))
        self.assertTrue(ok)
        self.assertEqual((self.docs / "Finance/a.pdf").read_bytes(), b"same")
        text = manifest.read_text()
        self.assertTrue(text.startswith("action\tsource\tdestination\tnote"))
        self.assertIn("bytes before 8, after 8, MATCH", text)

    def test_never_overwrites(self):
        a = self.put("a.pdf", b"new")
        old = self.put("a.pdf", b"old", self.docs)
        self.assertIn("already exists", self.problem(self.mv(a, "a.pdf"))[0])
        with self.assertRaises(x.Refused):
            x.move(a, old)
        self.assertEqual((a.read_bytes(), old.read_bytes()), (b"new", b"old"))

    def test_destination_appearing_after_the_check_is_skipped(self):
        a = self.put("a.pdf", b"new")
        plan = [self.mv(a, "a.pdf")]
        self.assertEqual(self.problem(*plan), {})
        self.put("a.pdf", b"old", self.docs)
        _, ok = x.apply(plan, self.cfg, trash=self.fake_trash, out=lambda s: None)
        self.assertFalse(ok)
        self.assertEqual(a.read_bytes(), b"new")

    def test_keep_copy_rules(self):
        a, b, other = self.put("a", b"same"), self.put("b", b"same"), self.put("c", b"diff")
        self.assertIn("does not exist", self.problem(self.rm(a, "exact", 1, keep=self.inbox / "gone"))[0])
        self.assertIn("not identical", self.problem(self.rm(a, "exact", 1, keep=other))[0])
        self.assertIn("itself", self.problem(self.rm(a, "exact", 1, keep=a))[0])
        both = self.problem(self.rm(a, "exact", 1, keep=b), self.rm(b, "exact", 1, keep=a))
        self.assertEqual(set(both), {0, 1})

    def test_unverified_trash_must_be_tier_2_with_a_note(self):
        a = self.put("a")
        self.assertIn("tier 2", self.problem(self.rm(a, "none", 1))[0])
        self.assertIn("note", self.problem({**self.rm(a), "note": ""})[0])
        self.assertEqual(self.problem(self.rm(a)), {})

    def test_zip_must_be_fully_extracted(self):
        z = self.zip("z.zip", {"a.txt": b"aaa", "b.txt": b"bbbb"})
        a = self.put("z/a.txt", b"aaa")
        self.assertIn("partial", self.problem(self.rm(z, "zip", 1))[0])
        self.put("z/b.txt", b"bbbb")
        self.assertEqual(self.problem(self.rm(z, "zip", 1)), {})
        self.assertIn(0, self.problem(self.rm(z, "zip", 1), self.rm(a)))

    def test_nested_items_move_before_parents_and_leftovers_are_trashed(self):
        deep, folder = self.put("bundle/in/deep.pdf", b"d"), self.inbox / "bundle"
        self.put("bundle/desktop.ini", b"os")
        _, ok = self.run_plan(self.rm(folder), self.mv(deep, "Travel/deep.pdf"))
        self.assertTrue(ok)
        self.assertFalse(folder.exists())
        self.assertTrue((self.docs / "Travel/deep.pdf").exists())
        items = [self.mv(folder, "f"), self.mv(folder / "in" / "deep.pdf", "d")]
        self.assertEqual(x.order(items)[0], items[1])

    def test_folder_with_contents_is_not_trashed(self):
        self.put("full/keep.pdf")
        self.assertIn("not empty", self.problem(self.rm(self.inbox / "full"))[0])

    def test_path_limits(self):
        a, outside = self.put("a"), self.put("o", base=self.root)
        filed = self.put("filed", base=self.docs)
        for item in (self.mv(outside, "o2"), self.mv(self.inbox, "all"), self.rm(filed),
                     {**self.mv(a, "x"), "destination": str(self.root / "elsewhere")},
                     self.mv(a, "Personal/Personal/a"), self.mv(a, "../escape")):
            self.assertIn(0, self.problem(item), item)
        self.assertEqual(set(self.problem(self.mv(a, "x"), self.mv(self.put("b"), "x"))), {1})

    def test_overlong_paths_are_refused(self):
        self.put("f/a.txt")
        self.assertEqual(self.problem(self.mv(self.inbox / "f", "f")), {})
        self.assertIn("-character path", self.problem(self.mv(self.inbox / "f", "n" * 250))[0])

    def test_webpage_pair_stays_together(self):
        page, js = self.put("p.html"), self.put("p_files/a.js")
        self.assertIn("pair", self.problem(self.mv(page, "Web/p.html"))[0])
        self.assertIn("pair", self.problem(self.mv(page, "Web/q.html"), self.mv(js.parent, "Web/p_files"))[0])
        self.assertTrue(self.run_plan(self.mv(page, "Web/p.html"), self.mv(js.parent, "Web/p_files"))[1])

    def test_security_files(self):
        k = self.put("vault.kdbx")
        self.assertIn(0, self.problem(self.rm(k)))
        self.assertIn(0, self.problem(self.mv(k, "vault.kdbx")))
        self.assertEqual(self.problem({**self.mv(k, ""), "destination": str(self.cfg["review"] / k.name)}), {})

    def test_running_program_is_skipped(self):
        e = self.put("tool.exe", b"MZ")
        for images, blocked in (({"tool.exe"}, True), (None, True), (set(), False)):
            with mock.patch.object(c, "running_images", return_value=images):
                self.assertEqual(0 in self.problem(self.rm(e)), blocked)

    def test_installer_needs_a_current_install(self):
        e = self.put("Thing-2.0.exe", b"MZ")
        for have, ok in (("2.1", True), ("1.9", False), (None, False)):
            apps = [("Thing", have)] if have else []
            with mock.patch.object(c, "installed_apps", return_value=apps), \
                    mock.patch.object(c, "running_images", return_value={"thing.exe"}):
                self.assertEqual(self.problem(self.rm(e, "installer", 1)) == {}, ok)

    def test_near_duplicates(self):
        def doc(rel, body, stamp):
            with zipfile.ZipFile(self.inbox / rel, "w") as z:
                z.writestr("word/document.xml", body)
                z.writestr("docProps/core.xml", stamp)
            return self.inbox / rel
        a, b, d = doc("a.docx", "hi", "1"), doc("b.docx", "hi", "2"), doc("d.docx", "no", "1")
        self.assertEqual(self.problem(self.rm(a, "content", 1, keep=b)), {})
        self.assertIn(0, self.problem(self.rm(a, "content", 1, keep=d)))
        t = self.put("a.txt", b"1"), self.put("b.txt", b"2")
        self.assertIn("not confirmed", self.problem(self.rm(t[0], "content", 1, keep=t[1]))[0])

    def test_dry_run_code_and_undo(self):
        a = self.put("a.pdf", b"abc")
        cfg, plan = self.root / "cfg.json", self.root / "plan.json"
        cfg.write_text(json.dumps({"inboxes": [str(self.inbox)], "archive": str(self.docs),
                                   "state_dir": str(self.root / "state")}))
        items = [self.mv(a, "Career/a.pdf")]
        plan.write_text(json.dumps({"items": items}))

        def run(*args):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                return x.main([*map(str, args), "--config", str(cfg)]), out.getvalue()
        code = x.code_for(items)
        rc, out = run(plan)
        self.assertEqual(rc, 0)
        self.assertIn(code, out)
        self.assertTrue(a.exists())
        self.assertEqual(run(plan, "--apply", "wrong")[0], 2)
        self.assertTrue(a.exists())
        self.assertEqual(run(plan, "--apply", code)[0], 0)
        self.assertFalse(a.exists())
        manifest = next((self.root / "state/manifests").iterdir())
        run("--undo", manifest)
        self.assertFalse(a.exists())
        self.assertEqual(run("--undo", manifest, "--apply", x.code_for(x.undo_items(manifest)))[0], 0)
        self.assertEqual(a.read_bytes(), b"abc")
