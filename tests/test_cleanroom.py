"""Tests for cleanroom's logic. Run from the repo root:  python -m unittest discover tests

Nothing here needs administrator rights or touches the real registry: the
"shadow copy" is a temp folder and the registry is a dict. The one exception
runs only as administrator, and makes and removes a key of its own.
"""

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import winreg
from unittest import mock

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
sys.path.insert(0, SRC)
import cleanroom as cr  # noqa: E402
import etw  # noqa: E402

SID = "S-1-5-21-111-222-333-1001"
DEV = {"\\device\\harddiskvolume3": "C:"}
SZ, DWORD = 1, 4


class PathTests(unittest.TestCase):
    def test_nt_to_dos(self):
        self.assertEqual(cr.nt_to_dos(r"\Device\HarddiskVolume3\Users\x\a.txt", DEV), r"C:\Users\x\a.txt")
        self.assertEqual(cr.nt_to_dos(r"\Device\HarddiskVolume3", DEV), "C:\\")
        self.assertIsNone(cr.nt_to_dos(r"\Device\NamedPipe\foo", DEV))
        self.assertIsNone(cr.nt_to_dos(r"\Device\HarddiskVolume9\x", DEV))
        self.assertEqual(cr.nt_to_dos(r"\Device\Mup\server\share\f", DEV), r"\\server\share\f")

    def test_map_kernel_key(self):
        m = cr.map_kernel_key
        self.assertEqual(m(r"\REGISTRY\MACHINE\SOFTWARE\Foo\Bar", SID), (r"HKLM\SOFTWARE\Foo\Bar", "SOFTWARE", r"Foo\Bar"))
        self.assertEqual(m(rf"\REGISTRY\USER\{SID}\Software\X", SID), (r"HKCU\Software\X", "NTUSER", r"Software\X"))
        self.assertEqual(m(rf"\REGISTRY\USER\{SID}_Classes\.abc", SID),
                         (r"HKCU\Software\Classes\.abc", "USRCLASS", ".abc"))
        # CurrentControlSet exists only while Windows runs, not in the hive file a
        # shadow copy holds, so it is named by the set it points at.
        self.assertEqual(m(r"\REGISTRY\MACHINE\SYSTEM\CurrentControlSet\Services\X", SID, "ControlSet002"),
                         (r"HKLM\SYSTEM\ControlSet002\Services\X", "SYSTEM", r"ControlSet002\Services\X"))
        self.assertEqual(m(r"\REGISTRY\MACHINE\SYSTEM\Select", SID, "ControlSet002"),
                         (r"HKLM\SYSTEM\Select", "SYSTEM", "Select"))
        self.assertRegex(cr.current_control_set(), r"^ControlSet\d{3}$")
        self.assertEqual(m(r"\REGISTRY\USER\S-1-5-18\Software", SID)[1], None)
        self.assertEqual(m(r"\REGISTRY\MACHINE\BCD00000000\x", SID)[1], None)
        self.assertIsNone(m(r"garbage", SID))


def ev(col, pid, prov, eid, **fields):
    col.on_event(pid, 0, prov, eid, lambda: fields)


class CollectorTests(unittest.TestCase):
    def test_follows_only_the_command_tree(self):
        col = cr.TraceCollector(root_pid=100, parent_pid=50, devmap=DEV, sid=SID)
        P, F, R = etw.PROCESS_GUID, etw.FILE_GUID, etw.REGISTRY_GUID
        # Before the root starts, PID 100 is some other program: ignored.
        ev(col, 100, F, 12, FileName=r"\Device\HarddiskVolume3\old\owner.txt", CreateOptions=5 << 24)
        ev(col, 50, P, 1, ProcessID=100, ParentProcessID=50, ImageName="pip.exe")
        ev(col, 100, P, 1, ProcessID=101, ParentProcessID=100, ImageName="python.exe")
        ev(col, 999, P, 1, ProcessID=102, ParentProcessID=999, ImageName="other.exe")
        ev(col, 101, F, 12, FileName=r"\Device\HarddiskVolume3\site\pkg\__init__.py", CreateOptions=5 << 24)
        ev(col, 101, F, 12, FileName=r"\Device\HarddiskVolume3\Windows\System32\kernel32.dll", CreateOptions=1 << 24)
        ev(col, 101, F, 12, FileName=r"\Device\HarddiskVolume3\site\pkg", CreateOptions=(3 << 24) | 1)
        ev(col, 101, F, 26, FilePath=r"\Device\HarddiskVolume3\tmp\gone.txt")
        ev(col, 102, F, 12, FileName=r"\Device\HarddiskVolume3\noise.txt", CreateOptions=5 << 24)
        ev(col, 101, F, 12, FileName=r"\Device\NamedPipe\x", CreateOptions=1 << 24)
        ev(col, 101, R, 1, Status=0, Disposition=1, BaseName="", RelativeName=rf"\REGISTRY\USER\{SID}\Software\New")
        ev(col, 101, R, 1, Status=0, Disposition=2, BaseName="", RelativeName=rf"\REGISTRY\USER\{SID}\Software\Old")
        ev(col, 101, R, 5, Status=0, KeyName=r"\REGISTRY\MACHINE\SOFTWARE\App", ValueName="Path")
        ev(col, 101, R, 6, Status=0xC0000034, KeyName=r"\REGISTRY\MACHINE\SOFTWARE\App", ValueName="Failed")
        ev(col, 101, R, 3, Status=0, KeyName=rf"\REGISTRY\USER\{SID}\Software\Doomed")
        ev(col, 101, P, 2, ProcessID=101)
        # PID 101 reused by something else after it exited: ignored.
        ev(col, 101, F, 12, FileName=r"\Device\HarddiskVolume3\later.txt", CreateOptions=5 << 24)

        files = {k: (v["write"], v["dir"]) for k, v in col.files.items()}
        self.assertEqual(files, {
            r"c:\site\pkg\__init__.py": (True, False),
            r"c:\windows\system32\kernel32.dll": (False, False),
            r"c:\site\pkg": (True, True),
            r"c:\tmp\gone.txt": (True, False),
        })
        self.assertEqual([p[0] for p in col.processes], [100, 101])
        self.assertEqual(list(col.keys_created), [r"hkcu\software\new"])
        self.assertEqual(list(col.keys_deleted), [r"hkcu\software\doomed"])
        self.assertEqual(list(col.values), [(r"hklm\software\app", "path")])

    def test_names_rebuilt_from_key_objects(self):
        # What a real trace looks like: names relative to open key objects.
        col = cr.TraceCollector(root_pid=100, parent_pid=50, devmap=DEV, sid=SID)
        P, R = etw.PROCESS_GUID, etw.REGISTRY_GUID
        ev(col, 50, P, 1, ProcessID=100, ParentProcessID=50, ImageName="python.exe")
        ev(col, 100, R, 2, Status=0, BaseObject=0, KeyObject=0xA, BaseName="", RelativeName=rf"\REGISTRY\USER\{SID}")
        ev(col, 100, R, 1, Status=0, Disposition=2, BaseObject=0xA, KeyObject=0xB, BaseName="", RelativeName="Software")
        ev(col, 100, R, 1, Status=0, Disposition=1, BaseObject=0xB, KeyObject=0xC, BaseName="", RelativeName="New")
        ev(col, 100, R, 1, Status=0, Disposition=1, BaseObject=0xC, KeyObject=0xD, BaseName="", RelativeName="Settings")
        ev(col, 100, R, 5, Status=0, KeyObject=0xD, KeyName="", ValueName="InstallDir")
        ev(col, 100, R, 2, Status=0, BaseObject=0xA, KeyObject=0xE, BaseName="", RelativeName=r"Software\Existing")
        ev(col, 100, R, 6, Status=0, KeyObject=0xE, KeyName="", ValueName="Remove")
        ev(col, 100, R, 3, Status=0, KeyObject=0xC, KeyName="")
        # A key object opened by something outside the tree: counted, not guessed.
        ev(col, 100, R, 5, Status=0, KeyObject=0xF, KeyName="", ValueName=r"\Device\HarddiskVolume3\x.exe")
        # After a close, the same object address means nothing any more.
        ev(col, 100, R, 13, Status=0, KeyObject=0xE, KeyName="")
        ev(col, 100, R, 5, Status=0, KeyObject=0xE, KeyName="", ValueName="Stale")
        self.assertEqual(list(col.keys_created), [r"hkcu\software\new", r"hkcu\software\new\settings"])
        self.assertEqual(list(col.keys_deleted), [r"hkcu\software\new"])
        self.assertEqual(sorted(col.values), [(r"hkcu\software\existing", "remove"),
                                              (r"hkcu\software\new\settings", "installdir")])
        self.assertEqual(col.unresolved, 2)
        # When the process exits, its key objects are forgotten too.
        ev(col, 100, P, 2, ProcessID=100)
        self.assertEqual(col.objects, {})


class FakeReg:
    def __init__(self, data):
        self.d = {k.lower(): {"values": dict(v.get("values", {})), "subkeys": list(v.get("subkeys", []))}
                  for k, v in data.items()}

    def read(self, key):
        v = self.d.get(key.lower())
        return None if v is None else {"values": dict(v["values"]), "subkeys": list(v["subkeys"])}

    def create_key(self, key):
        self.d.setdefault(key.lower(), {"values": {}, "subkeys": []})

    def set_value(self, key, name, typ, data):
        self.create_key(key)
        self.d[key.lower()]["values"][name] = cr.enc_value(typ, data)

    def delete_value(self, key, name):
        del self.d[key.lower()]["values"][name]

    def delete_key(self, key):
        del self.d[key.lower()]


class EndToEndLogicTests(unittest.TestCase):
    """A whole record -> undo -> verify cycle on temp folders and a fake registry."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="cleanroom-test-"))  # long names, as on disk
        self.live = os.path.join(self.tmp, "live")
        self.shadow = os.path.join(self.tmp, "shadow")
        os.makedirs(os.path.join(self.shadow, "olddir"))
        for name, text in (("keep.txt", "keep"), ("mod.txt", "old"), ("del.txt", "bye"), ("read.txt", "r"),
                           ("olddir\\inner.txt", "inner"), ("same.txt", "same")):
            with open(os.path.join(self.shadow, name), "w") as f:
                f.write(text)
        shutil.copytree(self.shadow, self.live)
        self.shadow_of = lambda p: p.replace(self.live, self.shadow, 1) if p.startswith(self.live) else None
        # what the "command" did
        time.sleep(0.02)
        with open(self.L("mod.txt"), "w") as f:
            f.write("new and longer")
        os.remove(self.L("del.txt"))
        shutil.rmtree(self.L("olddir"))
        os.makedirs(self.L("newdir"))
        with open(self.L("newdir\\a.txt"), "w") as f:
            f.write("a")
        with open(self.L("new.txt"), "w") as f:
            f.write("n")
        names = ["keep.txt", "mod.txt", "del.txt", "read.txt", "olddir", "olddir\\inner.txt", "newdir",
                 "newdir\\a.txt", "new.txt", "same.txt", "never-existed.tmp"]
        write = {"mod.txt", "del.txt", "olddir", "olddir\\inner.txt", "newdir", "newdir\\a.txt", "new.txt",
                 "same.txt", "never-existed.tmp"}
        self.cands = {self.L(n).lower(): {"path": self.L(n), "write": n in write,
                                          "dir": n in ("olddir", "newdir")} for n in names}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def L(self, rel):
        return os.path.join(self.live, rel)

    def session(self):
        files, unsupported = cr.classify_files(self.cands, self.shadow_of)
        self.assertEqual(unsupported, [])
        return {"id": "t", "command": ["x"], "started": time.time() - 5, "ended": time.time(), "state": "recorded",
                "shadows": {}, "files": files, "registry": [], "unsupported": []}

    def test_classify(self):
        s = self.session()
        got = sorted((os.path.relpath(c["path"], self.live), c["change"]) for c in s["files"])
        self.assertEqual(got, [("del.txt", "deleted"), ("mod.txt", "modified"), ("new.txt", "created"),
                               ("newdir", "created"), ("newdir\\a.txt", "created"),
                               ("olddir", "deleted"), ("olddir\\inner.txt", "deleted")])

    def test_undo_then_verify(self):
        s = self.session()
        reg = FakeReg({})
        problems, _, _ = cr.verify(s, reg_now=reg.read, places=[])
        # Nothing reverted yet: 7 changes, but the created folder newdir is not
        # flagged by itself while it still holds a file (that file is flagged).
        self.assertEqual(len(problems), 6)
        plan = cr.build_plan(s, reg_now=reg.read)
        self.assertFalse([st for st in plan["steps"] if st.get("changed_since")])
        sd = os.path.join(self.tmp, "session")
        res = cr.execute_plan(plan, s, sd, self.shadow_of, reg)
        self.assertTrue(all(r["ok"] for r in res), res)
        problems, checked, _ = cr.verify(s, reg_now=reg.read, places=[])
        self.assertEqual((problems, checked), ([], 7))
        for name in ("mod.txt", "del.txt", "olddir\\inner.txt"):
            with open(self.L(name)) as a, open(os.path.join(self.shadow, name)) as b:
                self.assertEqual(a.read(), b.read())
        self.assertFalse(os.path.exists(self.L("new.txt")))
        self.assertFalse(os.path.exists(self.L("newdir")))
        # removed and overwritten things were kept, not destroyed
        kept = os.path.join(sd, "undo-backup", self.L("new.txt").replace(":", "", 1).lstrip("\\"))
        self.assertTrue(os.path.exists(kept))

    def test_verify_when_a_recorded_file_is_now_a_folder(self):
        # An empty file the session changed, where a folder of that name now sits.
        os.makedirs(self.L("was-a-file"))
        s = {"id": "t", "started": time.time() - 5, "ended": time.time(), "registry": [], "files": [
            {"path": self.L("was-a-file"), "change": "modified", "dir": False,
             "before": {"dir": False, "size": 0, "mtime": 0, "sha256": "e3b0c442"}, "after": None}]}
        problems, checked, _ = cr.verify(s, reg_now=FakeReg({}).read, places=[])
        self.assertEqual((problems, checked), ([f"not the original content: {self.L('was-a-file')}"], 1))

    def test_changes_after_the_session_are_flagged_and_kept(self):
        s = self.session()
        time.sleep(0.02)
        with open(self.L("new.txt"), "a") as f:
            f.write(" user edit")
        with open(self.L("newdir\\mine.txt"), "w") as f:
            f.write("made by the user later")
        plan = cr.build_plan(s, reg_now=FakeReg({}).read)
        flagged = {os.path.relpath(st["path"], self.live) for st in plan["steps"] if st.get("changed_since")}
        self.assertEqual(flagged, {"new.txt"})
        res = cr.execute_plan(plan, s, os.path.join(self.tmp, "session"), self.shadow_of, FakeReg({}))
        self.assertTrue(os.path.exists(self.L("newdir\\mine.txt")))  # never in the record, never touched
        self.assertIn("kept", [r for r in res if r["what"] == self.L("newdir")][0]["note"])

    def test_folders_moved_in_or_out_bring_their_contents(self):
        """pip --target builds in a temp folder and renames it into place; the
        trace only names the folder. Moving a folder away is the mirror case."""
        os.makedirs(os.path.join(self.tmp, "staging", "pkg", "sub"))
        with open(os.path.join(self.tmp, "staging", "pkg", "sub", "f.py"), "w") as f:
            f.write("x")
        os.replace(os.path.join(self.tmp, "staging", "pkg"), self.L("pkg"))
        cands = {self.L("pkg").lower(): {"path": self.L("pkg"), "write": True, "dir": True},
                 self.L("olddir").lower(): {"path": self.L("olddir"), "write": False, "dir": True}}
        files, _ = cr.classify_files(cands, self.shadow_of)
        got = sorted((os.path.relpath(c["path"], self.live), c["change"]) for c in files)
        self.assertEqual(got, [("olddir", "deleted"), (r"olddir\inner.txt", "deleted"),
                               ("pkg", "created"), (r"pkg\sub", "created"), (r"pkg\sub\f.py", "created")])

    def test_a_new_junction_is_never_walked_and_undo_removes_only_the_link(self):
        """A junction made by the command can point at files that were there
        all along. They must not count as created, and undo must not touch them."""
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(os.path.join(outside, "sub"))
        with open(os.path.join(outside, "sub", "precious.txt"), "w") as f:
            f.write("was here before")
        link = self.L("link")
        r = subprocess.run(["cmd", "/c", "mklink", "/J", link, outside], capture_output=True, text=True)
        if r.returncode:
            self.skipTest("could not make a junction: " + (r.stdout + r.stderr).strip())
        self.assertTrue(cr.is_link(link))
        self.assertEqual(list(cr._walk_all(self.live)).count(os.path.join(link, "sub")), 0)
        cands = {link.lower(): {"path": link, "write": True, "dir": True}}
        files, unsupported = cr.classify_files(cands, self.shadow_of)
        self.assertEqual(unsupported, [])
        self.assertEqual([(c["path"], c["change"]) for c in files], [(link, "created")])
        s = {"id": "j", "files": files, "registry": []}
        plan = cr.build_plan(s, reg_now=FakeReg({}).read)
        res = cr.execute_plan(plan, s, os.path.join(self.tmp, "session"), self.shadow_of, FakeReg({}))
        self.assertTrue(all(x["ok"] for x in res), res)
        self.assertFalse(os.path.lexists(link))
        with open(os.path.join(outside, "sub", "precious.txt")) as f:
            self.assertEqual(f.read(), "was here before")

    def test_something_made_before_the_session_is_never_counted_as_made_by_it(self):
        # Not in the shadow copy at this path, for some reason this tool cannot see.
        # Undo would delete it, so it is left alone and listed instead.
        made = self.L("appeared.txt")
        with open(made, "w") as f:
            f.write("x")
        cands = {made.lower(): {"path": made, "write": False, "dir": False}}
        files, unsupported = cr.classify_files(cands, self.shadow_of, started=time.time() + 60)
        self.assertEqual(files, [])
        self.assertEqual([u["path"] for u in unsupported], [made])

    def test_something_renamed_goes_back_to_its_old_name(self):
        """A renamed file or folder keeps its creation time, so by that alone it
        was there before. Its number on the disk says which one it was."""
        os.makedirs(os.path.join(self.shadow, "pkg"))
        with open(os.path.join(self.shadow, "pkg", "old.py"), "w") as f:
            f.write("old")
        shutil.copytree(os.path.join(self.shadow, "pkg"), self.L("renamed"))
        shutil.copy2(os.path.join(self.shadow, "del.txt"), self.L("moved.txt"))
        for name in (r"renamed\added.py", "from elsewhere.txt"):
            with open(self.L(name), "w") as f:
                f.write("x")
        same = {os.path.join(self.shadow, "del.txt"): 1, self.L("moved.txt"): 1, os.path.join(self.shadow, "pkg"): 2,
                self.L("renamed"): 2, os.path.join(self.shadow, "pkg", "old.py"): 3, self.L(r"renamed\old.py"): 3}
        cands = {self.L(n).lower(): {"path": self.L(n), "write": True, "dir": n in ("pkg", "renamed")}
                 for n in ("moved.txt", "del.txt", "renamed", "pkg", "from elsewhere.txt")}
        new = {self.L(r"renamed\added.py")}
        with mock.patch.object(cr, "file_id", lambda p: same.get(p)), \
                mock.patch.object(cr, "_made_before", lambda p, t: p not in new):
            files, unsupported = cr.classify_files(cands, self.shadow_of, started=time.time())
        self.assertEqual([os.path.basename(u["path"]) for u in unsupported], ["from elsewhere.txt"])
        got = sorted((os.path.relpath(c["path"], self.live), c["change"]) for c in files)
        self.assertEqual(got, [("del.txt", "deleted"), ("moved.txt", "created"), ("pkg", "deleted"),
                               (r"pkg\old.py", "deleted"), ("renamed", "created"), (r"renamed\added.py", "created"),
                               (r"renamed\old.py", "created")])
        s = {"id": "m", "files": files, "registry": []}
        res = cr.execute_plan(cr.build_plan(s, reg_now=FakeReg({}).read), s, os.path.join(self.tmp, "session"),
                              self.shadow_of, FakeReg({}))
        self.assertTrue(all(r["ok"] for r in res), res)
        self.assertEqual([os.path.exists(self.L(n)) for n in ("moved.txt", "renamed", "from elsewhere.txt")],
                         [False, False, True])
        for name, text in (("del.txt", "bye"), (r"pkg\old.py", "old")):
            with open(self.L(name)) as f:
                self.assertEqual(f.read(), text)

    def test_a_file_keeps_its_number_when_renamed(self):
        n = cr.file_id(self.L("keep.txt"))
        self.assertTrue(n)
        os.rename(self.L("keep.txt"), self.L("kept.txt"))
        self.assertEqual(cr.file_id(self.L("kept.txt")), n)
        self.assertIsNone(cr.file_id(self.L("keep.txt")))

    def test_a_name_windows_refuses_is_not_a_change(self):
        # cmd.exe looks up a quoted program name with its quotes still on, and the trace sees it.
        odd = self.L('"C:\\Tools\\tool.cmd"')
        cands = {odd.lower(): {"path": odd, "write": True, "dir": False}}
        self.assertEqual(cr.classify_files(cands, self.shadow_of), ([], []))

    def test_refuses_anything_outside_the_record(self):
        s = self.session()
        plan = {"steps": [{"op": "remove_file", "path": self.L("keep.txt")}]}
        res = cr.execute_plan(plan, s, os.path.join(self.tmp, "session"), self.shadow_of, FakeReg({}))
        self.assertFalse(res[0]["ok"])
        self.assertTrue(os.path.exists(self.L("keep.txt")))


class ShadowPathTests(unittest.TestCase):
    """A shadow copy holds each file where it is on disk. A Windows bind link
    (how some packaged apps' AppData folders show at the usual place) or a
    junction above a path shows its files at another path. Here a junction
    makes live Roaming\\Python show store's files, while the shadow copy,
    like the disk under a bind link, has nothing at Roaming\\Python."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="cleanroom-link-"))
        self.live = os.path.join(self.tmp, "live")
        self.shadow = os.path.join(self.tmp, "shadow")
        for root in (self.live, self.shadow):
            os.makedirs(os.path.join(root, "store", "pkgs", "old"))
            os.makedirs(os.path.join(root, "Roaming"))
            for name in ("f.py", "gone.py"):
                with open(os.path.join(root, "store", "pkgs", "old", name), "w") as f:
                    f.write("original")
        self.via = os.path.join(self.live, "Roaming", "Python")
        r = subprocess.run(["cmd", "/c", "mklink", "/J", self.via, os.path.join(self.live, "store")],
                           capture_output=True, text=True)
        if r.returncode:
            self.skipTest("could not make a junction: " + (r.stdout + r.stderr).strip())
        # like the real one, it ignores case: Windows gives a real path with the case on disk
        self.shadow_of = lambda p: self.shadow + p[len(self.live):] if p.lower().startswith(self.live.lower()) else None

    def tearDown(self):
        if os.path.lexists(self.via):
            os.rmdir(self.via)  # the link only
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_files_are_compared_and_restored_where_they_really_are(self):
        pkgs = os.path.join(self.via, "pkgs")
        with open(os.path.join(pkgs, "new.py"), "w") as f:
            f.write("new")
        with open(os.path.join(pkgs, "old", "f.py"), "w") as f:
            f.write("changed by the session")
        os.remove(os.path.join(pkgs, "old", "gone.py"))
        cands = {p.lower(): {"path": p, "write": w, "dir": d} for p, w, d in (
            (pkgs, False, True),  # only looked at, as Python's startup looks at site-packages
            (os.path.join(pkgs, "new.py"), True, False),
            (os.path.join(pkgs, "old", "f.py"), True, False),
            (os.path.join(pkgs, "old", "gone.py"), True, False))}
        files, unsupported = cr.classify_files(cands, self.shadow_of)
        self.assertEqual(unsupported, [])
        self.assertEqual(sorted((os.path.relpath(c["path"], self.via), c["change"]) for c in files),
                         [(r"pkgs\new.py", "created"), (r"pkgs\old\f.py", "modified"),
                          (r"pkgs\old\gone.py", "deleted")])
        s = {"id": "l", "files": files, "registry": []}
        plan = cr.build_plan(s, reg_now=FakeReg({}).read)
        res = cr.execute_plan(plan, s, os.path.join(self.tmp, "session"), self.shadow_of, FakeReg({}))
        self.assertTrue(all(r["ok"] for r in res), res)
        for name in ("f.py", "gone.py"):
            with open(os.path.join(pkgs, "old", name)) as f:
                self.assertEqual(f.read(), "original")
        self.assertFalse(os.path.exists(os.path.join(pkgs, "new.py")))

    def test_leftovers_in_the_journal_are_matched_where_they_really_are(self):
        # The change journal names a new file where it is on disk, while a
        # leftover place is named by the usual path, here the link.
        store = os.path.join(self.live, "store")
        session = {"started": 100.0, "ended": 110.0, "usn": {"C:": ["1", 5]},
                   "files": [{"path": os.path.join(self.via, "kept.py"), "real": os.path.join(store, "kept.py")}]}
        journal = [os.path.join(store, "kept.py"), os.path.join(store, "stray.txt")]
        with mock.patch.object(cr, "LEFTOVER_PLACES", [self.via]), \
                mock.patch("filesearch.created_between", return_value=journal):
            found, how = cr.find_leftovers(session)
        self.assertEqual(how, "journal")
        self.assertEqual([p for p, _ in found], [os.path.join(store, "stray.txt")])


class RegistryLogicTests(unittest.TestCase):
    def test_classify_undo_verify(self):
        before = FakeReg({
            r"HKCU\Software\App": {"values": {"Path": cr.enc_value(SZ, "C:\\old"), "Gone": cr.enc_value(DWORD, 1),
                                              "Same": cr.enc_value(SZ, "x")}},
            r"HKCU\Software\Doomed": {"values": {"v": cr.enc_value(3, b"\x01\x02")}},
        })
        after = FakeReg({
            r"HKCU\Software\App": {"values": {"Path": cr.enc_value(SZ, "C:\\new"), "Added": cr.enc_value(SZ, "a"),
                                              "Same": cr.enc_value(SZ, "x")}},
            r"HKCU\Software\New": {"values": {"x": cr.enc_value(SZ, "1")}, "subkeys": ["Sub"]},
            r"HKCU\Software\New\Sub": {},
        })
        col = cr.TraceCollector(1, 0, DEV, SID)
        for k in (r"HKCU\Software\New", r"HKCU\Software\New\Sub"):
            col.keys_created[k.lower()] = (k, "NTUSER", k[5:])
        col.keys_deleted[r"hkcu\software\doomed"] = (r"HKCU\Software\Doomed", "NTUSER", r"Software\Doomed")
        for v in ("Path", "Gone", "Added", "Same"):
            col.values[(r"hkcu\software\app", v.lower())] = (r"HKCU\Software\App", "NTUSER", r"Software\App", v)
        col.values[(r"hkcu\software\new", "x")] = (r"HKCU\Software\New", "NTUSER", r"Software\New", "x")
        changes = cr.classify_registry(col, lambda hive, sub: before.read("HKCU\\" + sub), after.read)
        got = sorted((c["key"], c["value"], c["change"]) for c in changes)
        self.assertEqual(got, [
            (r"HKCU\Software\App", "Added", "value added"),
            (r"HKCU\Software\App", "Gone", "value deleted"),
            (r"HKCU\Software\App", "Path", "value changed"),
            (r"HKCU\Software\Doomed", None, "key deleted"),
            (r"HKCU\Software\New", None, "key created"),
            (r"HKCU\Software\New\Sub", None, "key created"),
        ])
        s = {"id": "r", "command": ["x"], "started": time.time(), "ended": time.time(), "state": "recorded",
             "shadows": {}, "files": [], "registry": changes, "unsupported": []}
        plan = cr.build_plan(s, reg_now=after.read)
        self.assertEqual([st["op"] for st in plan["steps"]],
                         ["restore_key", "restore_value", "restore_value", "delete_value", "delete_key", "delete_key"])
        self.assertEqual(plan["steps"][-2]["key"], r"HKCU\Software\New\Sub")  # children first
        tmp = tempfile.mkdtemp()
        try:
            res = cr.execute_plan(plan, s, tmp, lambda p: None, after)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertTrue(all(r["ok"] for r in res), res)
        self.assertEqual(after.d, before.d)
        problems, checked, _ = cr.verify(s, reg_now=after.read, places=[])
        self.assertEqual((problems, checked), ([], 6))


    def test_a_key_the_command_was_not_seen_to_make_is_never_deleted(self):
        """The old registry can lack a key that was there. Undo once deleted
        such a key with everything in it."""
        col = cr.TraceCollector(1, 0, DEV, SID)
        col.values[(r"hkcu\software\app", "v")] = (r"HKCU\Software\App", "NTUSER", r"Software\App", "v")
        after = FakeReg({r"HKCU\Software\App": {"values": {"v": cr.enc_value(SZ, "new"), "mine": cr.enc_value(SZ, "1")}}})
        unsupported = []
        self.assertEqual(cr.classify_registry(col, lambda hive, sub: None, after.read, unsupported), [])
        self.assertEqual([u["path"] for u in unsupported], [r"HKCU\Software\App"])

    def test_a_key_deleted_and_made_again_gets_all_its_values_back(self):
        """Deleting a key takes its values with it, and the trace names only the key."""
        key, sub = r"HKCU\Software\App", r"Software\App"
        before = FakeReg({key: {"values": {"lost": cr.enc_value(SZ, "1"), "same": cr.enc_value(SZ, "2")}}})
        after = FakeReg({key: {"values": {"same": cr.enc_value(SZ, "2"), "new": cr.enc_value(SZ, "3")}}})
        col = cr.TraceCollector(1, 0, DEV, SID)
        col.keys_deleted[key.lower()] = col.keys_created[key.lower()] = (key, "NTUSER", sub)
        changes = cr.classify_registry(col, lambda hive, s: before.read(key), after.read)
        self.assertEqual([(c["value"], c["change"]) for c in changes], [("lost", "value deleted"), ("new", "value added")])

    @unittest.skipUnless(cr.is_admin(), "only an administrator can copy the registry")
    def test_the_old_registry_is_as_it_was_a_moment_ago(self):
        """Read from the hive files, a key made just before was missing: Windows writes them later."""
        name = "Software\\SonarHiveTest"
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        self.addCleanup(winreg.DeleteKey, winreg.HKEY_CURRENT_USER, name)
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, name) as k:
            winreg.SetValueEx(k, "v", 0, SZ, "before")
            cr.save_hives(folder)
            winreg.SetValueEx(k, "v", 0, SZ, "after")
        hives = cr.SavedHives(folder)
        try:
            self.assertEqual(hives.read("NTUSER", name)["values"], {"v": [SZ, "before"]})
            for hive, sub in (("SOFTWARE", r"Microsoft\Windows NT\CurrentVersion"), ("SYSTEM", "Select"), ("USRCLASS", "")):
                self.assertIsNotNone(hives.read(hive, sub), hive)
        finally:
            hives.close()
        shutil.rmtree(folder)   # nothing holds the copies any more

    def test_a_hive_that_was_not_copied_is_an_error_not_an_empty_registry(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        with self.assertRaises(OSError):
            cr.SavedHives(folder).read("NTUSER", "Software")
        self.assertEqual(os.listdir(folder), [])

    def test_a_key_that_cannot_be_read_is_listed_not_fatal(self):
        col = cr.TraceCollector(1, 0, DEV, SID)
        col.values[(r"hkcu\software\app", "v")] = (r"HKCU\Software\App", "NTUSER", r"Software\App", "v")
        col.values[(r"hklm\software\locked", "v")] = (r"HKLM\SOFTWARE\Locked", "SOFTWARE", "Locked", "v")
        after = FakeReg({r"HKCU\Software\App": {"values": {"v": cr.enc_value(SZ, "new")}},
                         r"HKLM\SOFTWARE\Locked": {"values": {"v": cr.enc_value(SZ, "x")}}})

        def before(hive, sub):
            if sub == "Locked":
                raise PermissionError(5, "Access is denied")
            return {"values": {}, "subkeys": []}

        unsupported = []
        changes = cr.classify_registry(col, before, after.read, unsupported)
        self.assertEqual([(c["key"], c["change"]) for c in changes], [(r"HKCU\Software\App", "value added")])
        self.assertEqual([u["path"] for u in unsupported], [r"HKLM\SOFTWARE\Locked"])
        self.assertIn("Access is denied", unsupported[0]["reason"])


class DriveTests(unittest.TestCase):
    def test_c_is_always_copied(self):
        self.assertEqual(cr.norm_drives(None), ["C:"])
        self.assertEqual(cr.norm_drives(["d", "D:\\", "e:"]), ["C:", "D:", "E:"])
        with self.assertRaises(ValueError):
            cr.norm_drives(["data"])


class ValueEncodingTests(unittest.TestCase):
    def test_round_trip(self):
        for typ, data in ((1, "text"), (3, b"\x00\xff"), (4, 7), (7, ["a", "b"]), (0, None)):
            self.assertEqual(cr.dec_value(cr.enc_value(typ, data)), (typ, data))


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cleanroom test (x86) ")  # a space and brackets, as in Program Files (x86)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_batch_file_gets_its_arguments_as_typed(self):
        """npm and many other tools are .cmd files, which cmd.exe runs. Their
        folder, an argument with a space, or one holding & or | must not
        change what the program behind the batch file is given."""
        bat = os.path.join(self.tmp, "show args.cmd")
        with open(bat, "w") as f:
            f.write(f'@"{sys.executable}" -c "import sys; print(sys.argv[1:])" %*\n')
        for args in (["plain"], ["has space", "two"], ["a&b", "(x)", "c|d", "k=v"], ["C:\\dir with space\\"]):
            with self.subTest(args=args):
                r = subprocess.run(cr.resolve_command([bat] + args), capture_output=True, text=True)
                self.assertEqual(r.stdout.strip(), repr(args), r.stderr)

    def test_a_program_is_found_where_the_command_runs(self):
        """The window records in a folder of its own choosing, not in the one Sonar was started from."""
        with open(os.path.join(self.tmp, "zz-setup.cmd"), "w") as f:
            f.write("@echo ran\n")
        for name in ("zz-setup.cmd", "zz-setup", r".\zz-setup.cmd"):
            with self.subTest(name=name):
                self.assertIsNone(cr.find_program(name, os.path.dirname(self.tmp)))
                r = subprocess.run(cr.resolve_command([name], self.tmp), capture_output=True, text=True)
                self.assertEqual(r.stdout.strip(), "ran", r.stderr)

    def test_a_missing_program_is_said_before_windows_asks(self):
        out = io.StringIO()
        with mock.patch.object(cr, "record") as record, self.assertRaises(SystemExit) as e, \
                contextlib.redirect_stdout(out):
            cr.main(["run", "--", "zz-no-such-program", "x"])
        self.assertIn("zz-no-such-program", str(e.exception))
        record.assert_not_called()

    def test_the_command_process_is_noted_before_it_runs(self):
        # If this window closes mid-run, the helper still knows which process tree to record.
        p = cr.start_command([sys.executable, "-c", "pass"], self.tmp)
        try:
            self.assertEqual(cr.read_json(os.path.join(self.tmp, "root.json"))["root_pid"], p.pid)
        finally:
            p.kill()
            p.wait()

    def test_a_recording_cut_short_still_follows_the_command(self):
        cr.write_json(os.path.join(self.tmp, "root.json"), {"root_pid": 4242})
        info = cr.run_info(self.tmp)
        self.assertEqual((info["root_pid"], info["exit_code"], info["aborted"]), (4242, None, True))
        self.assertAlmostEqual(info["ended"], time.time(), delta=60)
        cr.write_json(os.path.join(self.tmp, "done.json"), {"exit_code": 3, "root_pid": 4242, "ended": 5.0})
        self.assertEqual(cr.run_info(self.tmp), {"exit_code": 3, "root_pid": 4242, "ended": 5.0})


class CommandLineTests(unittest.TestCase):
    """The commands that need no administrator rights, on sessions in a temp folder."""

    def setUp(self):
        self.saved = cr.SESSIONS
        cr.SESSIONS = tempfile.mkdtemp(prefix="cleanroom-sessions-")

    def tearDown(self):
        shutil.rmtree(cr.SESSIONS, ignore_errors=True)
        cr.SESSIONS = self.saved

    def add_session(self, name, **fields):
        s = {"id": name, "command": ["x"], "cwd": "C:\\", "started": time.time() - 5, "ended": time.time(),
             "exit_code": 0, "aborted": False, "state": "recorded", "shadows": {}, "files": [], "registry": [],
             "unsupported": [], "trace": {"processes": [], "unresolved_names": 0}}
        s.update(fields)
        os.makedirs(os.path.join(cr.SESSIONS, name))
        cr.write_json(os.path.join(cr.SESSIONS, name, "session.json"), s)
        return s

    def run_main(self, argv, stdin=""):
        out = io.StringIO()
        never_elevate = mock.patch.object(cr, "launch_helper", side_effect=AssertionError("asked for admin rights"))
        with contextlib.redirect_stdout(out), mock.patch.object(sys, "stdin", io.StringIO(stdin)), never_elevate:
            rc = cr.main(argv)
        return rc, out.getvalue()

    def test_a_name_that_fits_two_sessions_picks_neither(self):
        # accept deletes a shadow copy without asking, so a guess could lose the wrong session's undo.
        self.add_session("20261201-100000-pip-install-a")
        self.add_session("20261201-110000-npm-install-b")
        with self.assertRaises(SystemExit) as ctx:
            cr.find_session("20261201")
        self.assertIn("20261201-110000-npm-install-b", str(ctx.exception))
        self.assertEqual(cr.find_session("20261201-11")[1]["id"], "20261201-110000-npm-install-b")
        self.assertEqual(cr.find_session("20261201-100000-pip-install-a")[1]["id"], "20261201-100000-pip-install-a")

    def test_undo_with_no_answer_does_nothing(self):
        victim = os.path.join(cr.SESSIONS, "made-by-the-command.txt")
        with open(victim, "w") as f:
            f.write("x")
        self.add_session("20261201-100000-x", files=[{"path": victim, "change": "created", "dir": False,
                                                       "before": None, "after": cr.fingerprint(victim)}])
        rc, out = self.run_main(["undo"], stdin="")  # input closed: piped, or Ctrl+Z at the prompt
        self.assertEqual(rc, 1)
        self.assertIn("Nothing done.", out)
        self.assertTrue(os.path.exists(victim))

    def test_ctrl_c_is_a_message_not_a_traceback(self):
        self.add_session("20261201-100000-x")
        with mock.patch.object(cr, "build_plan", side_effect=KeyboardInterrupt):
            rc, out = self.run_main(["undo"])
        self.assertEqual(rc, 130)
        self.assertIn("Stopped", out)

    def test_show_all_lists_every_change_that_cannot_be_undone(self):
        self.add_session("20261201-100000-x",
                         unsupported=[{"path": f"C:\\locked\\{i}", "reason": "in use"} for i in range(12)])
        _, everything = self.run_main(["show", "--all"])
        _, short = self.run_main(["show"])
        self.assertEqual(everything.count("  ! C:\\locked\\"), 12)
        self.assertEqual(short.count("  ! C:\\locked\\"), 10)
        self.assertIn("2 more", short)

    def test_no_command_shows_how_to_use_it(self):
        rc, out = self.run_main([])
        self.assertEqual(rc, 0)
        self.assertIn("cleanroom run --", out)

    def test_list_reads_as_plain_english(self):
        self.add_session("20261201-100000-x", files=[{"path": "C:\\a", "change": "created", "dir": False}],
                         registry=[{"key": "HKCU\\Software\\a", "value": None, "change": "key created"}])
        _, out = self.run_main(["list"])
        self.assertIn("1 file change", out)
        self.assertIn("1 registry change", out)
        self.assertNotIn("changes", out)

    def test_undo_of_a_session_that_changed_nothing_says_so(self):
        self.add_session("20261201-100000-x")   # no files, no registry, shadow copy still held
        rc, out = self.run_main(["undo"])
        self.assertEqual(rc, 0)
        self.assertIn("recorded no changes", out)
        self.assertIn("cleanroom accept", out)

    def test_the_end_of_a_run_never_says_exit_code_none(self):
        self.assertEqual(cr.end_note("finished", 0, 4.04), "The command finished in 4.0 s (exit code 0).")
        for how in ("stopped", "not started"):
            with self.subTest(how=how):
                note = cr.end_note(how, None, 1.0)
                self.assertNotIn("None", note)
                self.assertNotIn("exit code", note)

    def test_show_says_when_the_recording_was_cut_short(self):
        self.add_session("20261201-100000-x", aborted=True, exit_code=None)  # as run_info leaves it
        _, cut = self.run_main(["show"])
        shutil.rmtree(os.path.join(cr.SESSIONS, "20261201-100000-x"))
        self.add_session("20261201-100000-x")
        _, whole = self.run_main(["show"])
        self.assertIn("cut short", cut)
        self.assertIn("exit code unknown", cut)
        self.assertNotIn("None", cut)
        self.assertNotIn("cut short", whole)
        self.assertIn("exit code 0", whole)


TRACE = {"events": 10, "events_in_tree": 4, "processes": [[1, 0, "C:\\x.exe"]], "seconds_read": 0.1,
         "seconds_compare": 0.1, "lost": 0, "unresolved_names": 0}


class Events:
    """Collects what record() reports, as the window does."""

    def __init__(self):
        self.seen = []

    def __getattr__(self, name):
        return lambda *a: self.seen.append((name,) + a)


class WindowApiTests(unittest.TestCase):
    """The pieces the Sonar window calls: the same work as the commands, told
    as data rather than printed."""

    setUp, tearDown, add_session = CommandLineTests.setUp, CommandLineTests.tearDown, CommandLineTests.add_session

    def sample(self):
        if os.path.isdir(os.path.join(cr.SESSIONS, "20261201-100000-x")):
            return cr.read_json(os.path.join(cr.SESSIONS, "20261201-100000-x", "session.json"))
        return self.add_session(
            "20261201-100000-x",
            files=[{"path": "C:\\p\\new", "change": "created", "dir": True},
                   {"path": "C:\\p\\new\\a.py", "change": "created", "dir": False},
                   {"path": "C:\\p\\old.txt", "change": "deleted", "dir": False},
                   {"path": "C:\\p\\c.json", "change": "modified", "dir": False}],
            registry=[{"key": "HKCU\\Software\\X", "value": None, "change": "key created"},
                      {"key": "HKCU\\Software\\X", "value": "V", "change": "value added"}])

    def test_change_rows_are_what_show_prints(self):
        s = self.sample()
        summary, rows = cr.change_rows(s)
        self.assertEqual(summary, "Files: 2 created, 1 changed, 1 deleted.   Registry: 1 key created, "
                                  "1 value added.")
        self.assertEqual(rows, [("~", "C:\\p\\c.json", ""), ("+", "C:\\p\\new", "   (+1 inside)"),
                                ("-", "C:\\p\\old.txt", ""), ("+ KEY ", "HKCU\\Software\\X", ""),
                                ("+ VALUE", "HKCU\\Software\\X", '  ->  "V"')])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cr.print_changes(s)
        self.assertEqual(out.getvalue().splitlines()[1:], [f"  {a} {b}{c}" for a, b, c in rows])

    def test_step_parts_are_what_undo_prints(self):
        step = {"op": "restore_value", "key": "HKCU\\E", "value": "Path", "changed_since": True, "note": "n"}
        self.assertEqual(cr.step_parts(step), ("restore value", 'HKCU\\E  ->  "Path"', True, "n"))
        self.assertEqual(cr.step_parts({"op": "remove_dir", "path": "C:\\d"}), ("remove folder", "C:\\d", False, None))

    def fake_windows(self, sd, result=None, cancelled=False):
        recorded = self.sample()
        def new_dir(cmd):
            os.makedirs(sd, exist_ok=True)
            return sd

        def helper(mode, session_dir, script="cleanroom.py"):
            if cancelled:
                raise cr.Cancelled("You said no to the administrator prompt, so nothing was done.")

        def wait(path, h, what, timeout=600):
            if path.endswith("result.json"):
                cr.write_json(path, result or {"ok": True})
                cr.write_json(os.path.join(sd, "session.json"), dict(recorded, trace=TRACE))

        import filesearch as fs
        return [mock.patch.object(cr, "new_session_dir", new_dir), mock.patch.object(cr, "launch_helper", helper),
                mock.patch.object(cr, "wait_for_file", wait), mock.patch.object(cr, "kernel32", mock.MagicMock()),
                mock.patch.object(cr, "ntdll", mock.MagicMock()), mock.patch.object(cr, "is_admin", return_value=False),
                mock.patch.object(fs, "journal_position", return_value=(1, 2))]

    def test_record_tells_each_step_and_returns_the_session(self):
        sd = os.path.join(cr.SESSIONS, "20261207-101500-x")
        proc = mock.Mock(pid=4321, _handle=7)
        proc.poll.return_value = 0
        ev = Events()
        with contextlib.ExitStack() as stack:
            for p in self.fake_windows(sd):
                stack.enter_context(p)
            stack.enter_context(mock.patch.object(cr, "job_active", return_value=(0, 1)))
            rc, got = cr.record(["x", "y"], None, False, "C:\\work", ev, start=lambda cmd, d: proc,
                                stop=lambda: False)
        self.assertEqual((rc, got), (0, sd))
        names = [e[0] for e in ev.seen]
        self.assertEqual(names, ["session", "asking", "starting", "recording", "ended", "recorded"])
        self.assertEqual(ev.seen[3][1:], (["x", "y"],))
        self.assertEqual(ev.seen[4][1:3], ("finished", 0))
        self.assertEqual(ev.seen[-1][1]["id"], "20261201-100000-x")
        self.assertEqual(cr.read_json(os.path.join(sd, "config.json"))["cwd"], "C:\\work")

    def test_record_can_be_stopped_from_the_window(self):
        sd = os.path.join(cr.SESSIONS, "20261207-101500-x")
        proc = mock.Mock(pid=4321, _handle=7)
        proc.poll.return_value = None   # still running until the job is ended
        ev = Events()
        with contextlib.ExitStack() as stack:
            for p in self.fake_windows(sd):
                stack.enter_context(p)
            stack.enter_context(mock.patch.object(cr, "job_active", return_value=(0, 1)))
            rc, _ = cr.record(["x"], None, False, "C:\\", ev, start=lambda cmd, d: proc, stop=lambda: True)
            cr.kernel32.TerminateJobObject.assert_called_once()
        self.assertEqual(rc, 0)
        self.assertIn(("ended", "stopped", None), [e[:3] for e in ev.seen])

    def test_record_declined_or_failed(self):
        sd = os.path.join(cr.SESSIONS, "20261207-101500-x")
        ev = Events()
        with contextlib.ExitStack() as stack:
            for p in self.fake_windows(sd, cancelled=True):
                stack.enter_context(p)
            rc, got = cr.record(["x"], None, False, "C:\\", ev, start=lambda cmd, d: None, stop=lambda: False)
        self.assertEqual((rc, got), (1, None))
        self.assertEqual(ev.seen[-1][0], "cancelled")
        self.assertFalse(os.path.exists(sd))
        ev = Events()
        proc = mock.Mock(pid=1, _handle=7)
        proc.poll.return_value = 0
        with contextlib.ExitStack() as stack:
            for p in self.fake_windows(sd, result={"ok": False, "error": "OSError: no trace"}):
                stack.enter_context(p)
            stack.enter_context(mock.patch.object(cr, "job_active", return_value=(0, 1)))
            rc, _ = cr.record(["x"], None, False, "C:\\", ev, start=lambda cmd, d: proc, stop=lambda: False)
        self.assertEqual(rc, 1)
        self.assertEqual(ev.seen[-1][:2], ("failed", "OSError: no trace"))

    def test_undo_accept_and_verify_return_their_results(self):
        s = self.sample()
        sd = os.path.join(cr.SESSIONS, s["id"])
        plan = {"steps": [{"op": "remove_dir", "path": "C:\\p\\new"}]}

        def helper(mode, session_dir, script="cleanroom.py"):
            name = {"_undo": "undo-result.json", "_accept": "accept-result.json"}[mode]
            cr.write_json(os.path.join(session_dir, name), {"results": [{"what": "x", "ok": True}]}
                          if mode == "_undo" else {"ok": True})

        with mock.patch.object(cr, "launch_helper", helper), mock.patch.object(cr, "wait_for_file"):
            res = cr.run_undo(sd, plan, keep_shadow=True)
            self.assertEqual(res, {"results": [{"what": "x", "ok": True}]})
            self.assertTrue(cr.read_json(os.path.join(sd, "undo-plan.json"))["keep_shadow"])
            self.assertEqual(cr.run_accept(sd), {"ok": True})
        with mock.patch.object(cr, "verify", return_value=(["still there"], 3, None)), \
                mock.patch.object(cr, "find_leftovers", return_value=([("C:\\t", 0)], "journal")) as look:
            v = cr.verify_session(s, everywhere=True)
        look.assert_called_once_with(s, everywhere=True)
        self.assertEqual((v["problems"], v["checked"], v["leftovers"], v["how"]),
                         (["still there"], 3, [("C:\\t", 0)], "journal"))


if __name__ == "__main__":
    unittest.main()
