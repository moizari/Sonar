"""The command line must not change when the window uses the same code.

Each test runs a command, or the function that prints its output, on fixed
input and compares the result with a file in tests/golden, written from the
code as it was before the window took over these tools (v1.0.0). Times, temp
folders and timestamps that differ on every run are replaced first.

To write the files again after a change that is meant to alter the output:
    set SONAR_WRITE_GOLDEN=1 && python -m unittest tests.test_cli_unchanged
"""

import argparse
import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))
sys.path.insert(0, HERE)
import cleanroom as cr  # noqa: E402
import filesearch as fs  # noqa: E402
import regsearch as rs  # noqa: E402

GOLDEN = os.path.join(HERE, "golden")
WRITE = os.environ.get("SONAR_WRITE_GOLDEN") == "1"
STARTED = 1796482800.0   # a fixed moment for the made-up sessions


class Golden(unittest.TestCase):
    def check(self, name, text):
        path = os.path.join(GOLDEN, name)
        if WRITE:
            os.makedirs(GOLDEN, exist_ok=True)
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            return
        with open(path, encoding="utf-8") as f:
            want = f.read()
        self.assertEqual(text, want, f"output differs from tests/golden/{name}")


def run(fn, *args, stdin=""):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
            mock.patch.object(sys, "stdin", io.StringIO(stdin)):
        try:
            rc = fn(*args)
        except SystemExit as e:
            rc = f"SystemExit({e.code!r})"
    return f"exit: {rc}\n--- stdout\n{out.getvalue()}--- stderr\n{err.getvalue()}"


# --------------------------------------------------------------------------
# Every command, flag, default and choice, read from the parsers themselves
# --------------------------------------------------------------------------

def describe(parser, depth=0):
    lines = []
    for a in parser._actions:
        kind = type(a).__name__
        if isinstance(a, argparse._SubParsersAction):
            for name, sub in sorted(a.choices.items()):
                lines.append("  " * depth + f"command {name}")
                lines += describe(sub, depth + 1)
            continue
        hidden = a.help == argparse.SUPPRESS
        lines.append("  " * depth + json.dumps(
            {"kind": kind, "flags": a.option_strings, "dest": a.dest, "nargs": a.nargs,
             "default": None if a.dest == "jobs" else repr(a.default), "choices": a.choices,
             "required": a.required if a.option_strings else None, "metavar": a.metavar, "hidden": hidden,
             "type": getattr(a.type, "__name__", None)}, sort_keys=True))
    return lines


class Caught(Exception):
    pass


def parser_of(main, argv):
    """The parser main() builds for argv, caught as it starts to parse."""
    seen = []

    def grab(self, *a, **k):
        seen.append(self)
        raise Caught

    with mock.patch.object(argparse.ArgumentParser, "parse_args", grab):
        try:
            main(argv)
        except Caught:
            pass
    return seen[0]


class ParserTests(Golden):
    def test_regsearch_commands_and_flags(self):
        self.check("regsearch-parser.txt", "\n".join(describe(rs.build_parser())) + "\n")

    def test_cleanroom_commands_and_flags(self):
        self.check("cleanroom-parser.txt", "\n".join(describe(parser_of(cr.main, ["list"]))) + "\n")

    def test_filesearch_commands_and_flags(self):
        out = []
        for argv in (["x"], ["build"], ["info"], ["here", "C:\\"], ["shell-install"], ["shell-uninstall"],
                     ["catch-up"], ["keep-current", "status"]):
            out.append(f"argv {argv[0]}")
            out += describe(parser_of(fs.main, argv), 1)
        self.check("filesearch-parser.txt", "\n".join(out) + "\n")

    def test_the_cmd_files_run_the_same_scripts(self):
        root = os.path.dirname(HERE)
        for tool in ("filesearch", "regsearch", "cleanroom"):
            with open(os.path.join(root, tool + ".cmd"), encoding="utf-8") as f:
                self.assertIn(f'"%~dp0src\\{tool}.py" %*', f.read(), tool)


# --------------------------------------------------------------------------
# regsearch
# --------------------------------------------------------------------------

MATCHES = [
    ("KEY", r"HKCU\Software\Spandrel", None, None, ["spandrel"]),
    ("NAME", r"HKCU\Software\Microsoft\Windows\Run", "SpandrelHelper", r"C:\Tools\sh.exe --quiet", ["spandrel"]),
    ("DATA", r"HKCU\Environment", "Path", r"C:\a;C:\Tools\Spandrel\bin;C:\b", ["spandrel"]),
    ("DATA", r"HKLM\SOFTWARE\Classes\.gguf", "", "Spandrel.Model", ["spandrel", "model"]),
]

DIFF = {
    "meta_old": {"created_text": "2026-12-05 19:23:00", "roots": ["HKCU"], "folders": ["C:\\Tools"]},
    "meta_new": {"created_text": "2026-12-05 21:05:00", "roots": ["HKCU"], "folders": ["C:\\Tools"]},
    "keys_added": [(r"HKCU\Software\NewApp", 1), (r"HKCU\Software\NewApp\Settings", 2)],
    "keys_removed": [(r"HKCU\Software\Old", 0)],
    "vals_added": [(r"HKCU\Software\Microsoft\Windows\Run", "Added", "C:\\added.exe")],
    "vals_removed": [(r"HKCU\Software\Multi", "Paths", "C:\\a\nD:\\b")],
    "vals_changed": [(r"HKCU\Software\Microsoft\Windows\Run", "Updater", "u.exe --quiet", "u.exe --silent"),
                     (r"HKCU\Software\X", "Plain", None, "1"), (r"HKCU\Software\X", "Bin", None, None)],
    "files_added": [("C:\\Tools\\new", 0, 1), ("C:\\Tools\\new\\a.txt", 5, 0), ("C:\\Tools\\link", 0, 2),
                    ("C:\\Tools\\big.bin", 3_500_000, 0)],
    "files_removed": [("C:\\Tools\\gone.txt", 12, 0)],
    "files_changed": [("C:\\Tools\\config.ini", 3, 7)],
}


class RegsearchOutputTests(Golden):
    def test_matches(self):
        found = rs.tidy(MATCHES, ["spandrel", "model"])
        self.check("regsearch-matches.txt", run(rs.print_matches, found, ["spandrel", "model"], 500)
                   + run(rs.print_matches, found, ["spandrel"], 2))

    def test_diff(self):
        self.check("regsearch-diff.txt", run(rs.print_diff, DIFF) + run(rs.print_diff, DIFF, 2)
                   + run(rs.print_diff, rs.filter_diff(DIFF, ["tools"], ["gone"])))

    def test_summaries(self):
        text = "\n".join([rs.match_summary([], ["a"]), rs.match_summary(MATCHES, ["spandrel"]),
                          rs.match_summary(MATCHES, ["spandrel", "model"])])
        self.check("regsearch-summaries.txt", text + "\n")

    def test_snap_info_and_diff_commands(self):
        import test_regsearch as tr
        saved = rs.DATA_DIR
        rs.DATA_DIR = tempfile.mkdtemp(prefix="sonar-golden-")
        real_write = rs.write_snapshot

        def fake_write(path, roots, folders, jobs=8, api=None, progress=True):
            return real_write(path, roots, [], jobs=2, api=rs.FakeRegistry(tr.sample_tree()), progress=False)

        try:
            with mock.patch.object(rs, "write_snapshot", fake_write):
                text = run(rs.main, ["snap", "before", "--root", "HKCU", "--no-files"])
                text += run(rs.main, ["info", "before"])
                text += run(rs.main, ["diff", "before"])
                text += run(rs.main, ["diff", "before", "nothing-here"])
                text += run(rs.main, ["info", "nothing-here"])
                metas = [rs._read_snapshot_meta(rs.snap_path(n)) for n in ("before", "before-now")]
            for m in metas:
                text = text.replace(m["created_text"], "<TAKEN>")
            text = text.replace(rs.DATA_DIR, "<DATA>")
            text = re.sub(r"\d+(\.\d+)? s\b", "<N> s", text)
            text = re.sub(r"\d+(\.\d+)? KB", "<SIZE>", text)
            text = re.sub(r"\((less than a minute|\d+ min) ago\)", "(<AGE> ago)", text)
            self.check("regsearch-commands.txt", text)
        finally:
            shutil.rmtree(rs.DATA_DIR, ignore_errors=True)
            rs.DATA_DIR = saved


# --------------------------------------------------------------------------
# cleanroom
# --------------------------------------------------------------------------

def session(name, **fields):
    s = {"id": name, "command": ["pip", "install", "spandrel"], "cwd": "C:\\Users\\alex", "started": STARTED,
         "ended": STARTED + 14, "exit_code": 0, "aborted": False, "state": "recorded", "shadows": {},
         "files": [
             {"path": "C:\\py\\site-packages\\spandrel", "change": "created", "dir": True},
             {"path": "C:\\py\\site-packages\\spandrel\\__init__.py", "change": "created", "dir": False},
             {"path": "C:\\py\\site-packages\\spandrel\\model.py", "change": "created", "dir": False},
             {"path": "C:\\Users\\alex\\AppData\\Local\\pip\\selfcheck.json", "change": "modified", "dir": False},
             {"path": "C:\\Users\\alex\\AppData\\Local\\Temp\\wheel.lock", "change": "deleted", "dir": False},
         ],
         "registry": [
             {"key": "HKCU\\Software\\Spandrel", "value": None, "change": "key created"},
             {"key": "HKCU\\Software\\Spandrel", "value": "Version", "change": "value added"},
             {"key": "HKCU\\Environment", "value": "Path", "change": "value changed"},
         ],
         "unsupported": [{"path": "C:\\Temp\\link", "reason": "a symlink or junction was removed"}],
         "trace": {"events": 52310, "events_in_tree": 1820, "processes": [[1, 0, "C:\\py\\python.exe"],
                                                                         [2, 1, "C:\\py\\pip.exe"]],
                   "seconds_read": 1.2, "seconds_compare": 0.4, "lost": 0, "unresolved_names": 2}}
    s.update(fields)
    return s


PLAN = {"steps": [
    {"op": "remove_dir", "path": "C:\\py\\site-packages\\spandrel"},
    {"op": "restore_file", "path": "C:\\Users\\alex\\AppData\\Local\\pip\\selfcheck.json", "changed_since": True},
    {"op": "restore_file", "path": "C:\\Users\\alex\\AppData\\Local\\Temp\\wheel.lock"},
    {"op": "delete_key", "key": "HKCU\\Software\\Spandrel"},
    {"op": "restore_value", "key": "HKCU\\Environment", "value": "Path", "note": "it was REG_EXPAND_SZ"},
]}


class CleanroomCase(Golden):
    def setUp(self):
        self.saved = cr.SESSIONS
        cr.SESSIONS = tempfile.mkdtemp(prefix="sonar-golden-sessions-")

    def tearDown(self):
        shutil.rmtree(cr.SESSIONS, ignore_errors=True)
        cr.SESSIONS = self.saved

    def add(self, name, **fields):
        s = session(name, **fields)
        os.makedirs(os.path.join(cr.SESSIONS, name))
        cr.write_json(os.path.join(cr.SESSIONS, name, "session.json"), s)
        return s

    def clean(self, text):
        text = text.replace(cr.SESSIONS, "<SESSIONS>")
        text = text.replace(cr.now_text(STARTED), "<STARTED>")
        return re.sub(r"\d+\.\d s\b", "<N> s", text)


class CleanroomOutputTests(CleanroomCase):
    def test_show_and_list(self):
        self.add("20261201-100000-pip-install-spandrel")
        self.add("20261202-100000-winget", state="undone", shadows_deleted=True, files=[], registry=[],
                 unsupported=[], command=["winget", "install", "x y"])
        text = run(cr.main, ["list"]) + run(cr.main, ["show", "20261201"]) + run(cr.main, ["show", "--all"])
        text += run(cr.main, ["show", "nope"])
        self.check("cleanroom-show-list.txt", self.clean(text))

    def test_changes_and_steps(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cr.print_changes(session("x"), limit=3)
            for s in PLAN["steps"]:
                print(cr.describe_step(s))
            print(cr.unresolved_text(1))
            for how, rc in (("finished", 0), ("finished", 3), ("stopped", None), ("not started", None)):
                print(cr.end_note(how, rc, 2.25))
        self.check("cleanroom-changes.txt", out.getvalue())

    def test_undo_verify_and_accept(self):
        name = "20261201-100000-pip-install-spandrel"
        sd = os.path.join(cr.SESSIONS, name)
        self.add(name)

        def helper(mode, session_dir, script="cleanroom.py"):
            result = {"_undo": ("undo-result.json", {"results": [
                {"what": "remove folder C:\\py\\site-packages\\spandrel", "ok": True},
                {"what": "restore C:\\Users\\alex\\AppData\\Local\\pip\\selfcheck.json", "ok": True,
                 "note": "kept today's copy in undo-backup"},
                {"what": "remove key HKCU\\Software\\Spandrel", "ok": False, "error": "Access is denied"}]}),
                "_accept": ("accept-result.json", {"ok": True})}[mode]
            cr.write_json(os.path.join(session_dir, result[0]), result[1])
            return None

        verify = mock.patch.object(cr, "verify", return_value=(["HKCU\\Software\\Spandrel still there"], 8, None))
        leftovers = mock.patch.object(cr, "find_leftovers",
                                      return_value=([("C:\\Users\\alex\\.cache\\spandrel", 3)], "journal"))
        with mock.patch.object(cr, "build_plan", return_value=json.loads(json.dumps(PLAN))), \
                mock.patch.object(cr, "launch_helper", helper), \
                mock.patch.object(cr, "wait_for_file", lambda *a, **k: None), verify, leftovers:
            text = run(cr.main, ["undo"], stdin="no\n")
            text += run(cr.main, ["undo", "--yes", "--keep-shadow"])
            text += run(cr.main, ["undo", "--yes"])
            text += run(cr.main, ["verify", "--everywhere"])
            text += run(cr.main, ["accept"])
        self.assertTrue(os.path.exists(os.path.join(sd, "undo-plan.json")))
        with mock.patch.object(cr, "launch_helper", side_effect=cr.Cancelled("You said no to the administrator "
                                                                              "prompt, so nothing was done.")):
            text += run(cr.main, ["accept"])
        with mock.patch.object(cr, "verify", return_value=([], 8, None)), \
                mock.patch.object(cr, "find_leftovers", return_value=([], "walk")):
            text += run(cr.main, ["verify"])
        self.check("cleanroom-undo.txt", self.clean(text))


class FakeProcess:
    def __init__(self, pid=4321, rc=0, interrupt=False):
        self.pid, self._handle, self.rc, self.interrupt = pid, 77, rc, interrupt

    def wait(self):
        if self.interrupt:
            raise KeyboardInterrupt
        return self.rc

    def poll(self):
        if self.interrupt:
            raise KeyboardInterrupt
        return self.rc


class CleanroomRunTests(CleanroomCase):
    """`cleanroom run` with Windows' side faked: no prompt, no trace, no shadow copy."""

    def record(self, start, result=None, admin=False, active=((0, 1),), cancelled=False, argv=None):
        sd = os.path.join(cr.SESSIONS, "20261207-101500-pip-install-spandrel")

        def new_dir(cmd):
            os.makedirs(sd, exist_ok=True)
            return sd

        def helper(mode, session_dir, script="cleanroom.py"):
            if cancelled:
                raise cr.Cancelled("You said no to the administrator prompt, so nothing was done.")
            return None

        def wait(path, h, what, timeout=600):
            if path.endswith("result.json"):
                cr.write_json(path, result or {"ok": True})
                cr.write_json(os.path.join(sd, "session.json"), session("20261207-101500-pip-install-spandrel"))

        counts = iter(list(active) + [(0, 1)] * 100)
        kernel = mock.MagicMock()
        with mock.patch.object(cr, "new_session_dir", new_dir), mock.patch.object(cr, "launch_helper", helper), \
                mock.patch.object(cr, "wait_for_file", wait), mock.patch.object(cr, "start_command", start), \
                mock.patch.object(cr, "kernel32", kernel), mock.patch.object(cr, "ntdll", mock.MagicMock()), \
                mock.patch.object(cr, "job_active", lambda job: next(counts)), \
                mock.patch.object(cr, "is_admin", return_value=admin), \
                mock.patch.object(cr, "missing_program", return_value=None), \
                mock.patch.object(fs, "journal_position", return_value=(1, 2)):
            text = run(cr.main, argv or ["run", "--", "pip", "install", "spandrel"])
        done = os.path.join(sd, "done.json")
        tail = ""
        if os.path.exists(done):
            d = cr.read_json(done)
            tail = f"--- done.json exit_code={d['exit_code']} root_pid={d['root_pid']}\n"
        return self.clean(text) + tail

    def test_a_recording_from_start_to_record(self):
        text = self.record(lambda cmd, sd: FakeProcess())
        text += self.record(lambda cmd, sd: FakeProcess(rc=2), admin=True)
        self.check("cleanroom-run.txt", text)

    def test_stopped_not_started_failed_and_declined(self):
        def missing(cmd, sd):
            raise FileNotFoundError(2, "The system cannot find the file specified")

        text = self.record(lambda cmd, sd: FakeProcess(interrupt=True))
        text += self.record(missing)
        text += self.record(lambda cmd, sd: FakeProcess(), result={"ok": False, "error": "OSError: trace"})
        text += self.record(lambda cmd, sd: FakeProcess(), cancelled=True)
        text += self.record(lambda cmd, sd: FakeProcess(), argv=["run"])
        text += self.record(lambda cmd, sd: FakeProcess(), argv=["run", "--drive", "nope", "--", "x"])
        self.check("cleanroom-run-other.txt", text)

    def test_children_still_running_are_waited_for(self):
        start = time.time
        clock = iter(range(0, 1000, 3))
        with mock.patch.object(cr.time, "time", lambda: next(clock)), mock.patch.object(cr.time, "sleep"):
            text = self.record(lambda cmd, sd: FakeProcess(), active=[(2, 3), (2, 3), (0, 3)])
        self.assertIsNotNone(start)
        self.check("cleanroom-run-children.txt", text)


if __name__ == "__main__":
    unittest.main()
