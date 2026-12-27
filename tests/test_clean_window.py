"""Tests for the Clean room tab of the Sonar window.
Run from the repo root:  python -m unittest discover tests

Sessions live in a temp folder. The elevated helper, the trace and the
command's console are all stand-ins: nothing asks for admin rights, and
nothing is recorded or undone for real.
"""

import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))
sys.path.insert(0, HERE)
import cleanroom as cr  # noqa: E402
import cleanroom_window as cw  # noqa: E402
import console  # noqa: E402
import test_window as tw  # noqa: E402

SAMPLE = dict(
    files=[{"path": "C:\\p\\new", "change": "created", "dir": True},
           {"path": "C:\\p\\new\\a.py", "change": "created", "dir": False},
           {"path": "C:\\p\\old.txt", "change": "deleted", "dir": False},
           {"path": "C:\\p\\c.json", "change": "modified", "dir": False}],
    registry=[{"key": "HKCU\\Software\\X", "value": None, "change": "key created"},
              {"key": "HKCU\\Software\\X", "value": "V", "change": "value added"}])


class FakePty:
    """Stands in for console.PtyProcess: says hello, then takes what is typed."""
    made = []

    def __init__(self, cmd, cwd, cols, rows, on_output):
        self.cmd, self.cwd, self.on_output = cmd, cwd, on_output
        self.pid, self._handle, self.typed, self.closed = 4321, 7, [], False
        self.returncode = None
        FakePty.made.append(self)
        on_output("hello from the command\r\n")

    def write(self, data):
        self.typed.append(data)

    def resize(self, cols, rows):
        pass

    def poll(self):
        return self.returncode

    def close(self):
        self.closed = True

    def kill(self):
        self.close()


class CleanTabCase(tw.WindowCase):

    def setUp(self):
        super().setUp()
        FakePty.made = []
        self.sessions = tempfile.mkdtemp(prefix="sonar-clean-")
        self.addCleanup(shutil.rmtree, self.sessions, True)
        self.real_missing = cr.missing_program   # most tests record commands this PC need not have
        for target, name, value in ((cr, "SESSIONS", self.sessions), (console, "PtyProcess", FakePty),
                                    (cr, "missing_program", lambda cmd, cwd=None: None),
                                    (cr, "is_admin", lambda: False)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def add_session(self, name, **fields):
        s = {"id": name, "command": ["pip", "install", "x"], "cwd": "C:\\work", "started": time.time() - 60,
             "ended": time.time() - 45, "exit_code": 0, "aborted": False, "state": "recorded", "shadows": {},
             "files": [], "registry": [], "unsupported": [], "trace": {"processes": [], "unresolved_names": 0}}
        s.update(fields)
        os.makedirs(os.path.join(self.sessions, name), exist_ok=True)
        cr.write_json(os.path.join(self.sessions, name, "session.json"), s)
        return s

    def page(self, dark=None):
        app = self.make(dark=dark)
        app.show_tab("cleanroom")
        return app, app.pages["cleanroom"]

    def test_a_missing_program_is_said_before_windows_asks(self):
        _app, p = self.page()
        p.command.set("zz-no-such-program /S")
        with mock.patch.object(cr, "missing_program", self.real_missing), mock.patch.object(cr, "record") as record:
            p.record()
            record.assert_not_called()
        self.assertFalse(p.busy)
        self.assertEqual(p.sessions.title, "Can’t find zz-no-such-program.")

    def fake_record(self, steps, gate=None):
        """A cr.record that tells the report the given steps. 'run' starts the
        command through the page's start, 'wait' holds until gate is set or
        the page asks to stop."""
        seen = {}

        def record(cmd, drives, keep_trace, cwd, report, start=None, stop=None):
            seen.update(cmd=cmd, drives=drives, cwd=cwd)
            sd = os.path.join(self.sessions, "20261207-120000-pip-install-x")
            os.makedirs(sd, exist_ok=True)
            how = "finished"
            for step in steps:
                if step == "session":
                    report.session(sd)
                elif step == "asking":
                    report.asking(False)
                elif step == "cancelled":
                    shutil.rmtree(sd)
                    report.cancelled("You said no to the administrator prompt, so nothing was done.")
                    return 1, None
                elif step == "starting":
                    report.starting(drives)
                elif step == "recording":
                    report.recording(cmd)
                elif step == "run":
                    seen["proc"] = start(cmd, sd)
                elif step == "wait":
                    while not gate.is_set():
                        if stop():
                            how = "stopped"
                            break
                        time.sleep(0.01)
                elif step == "ended":
                    report.ended(how, 0 if how == "finished" else None, 1.5)
                elif step == "failed":
                    report.failed("OSError: no trace", sd)
                    return 1, sd
                elif step == "recorded":
                    s = self.add_session(os.path.basename(sd), **SAMPLE)
                    report.recorded(s)
            return 0, sd

        return record, seen


class StartTests(CleanTabCase):

    def test_with_no_sessions_it_says_what_the_tab_is_for(self):
        app, p = self.page()
        self.assertEqual(p.view, "start")
        self.assertEqual(p.sessions.state, "start")
        self.assertEqual(p.sessions.title, "Nothing recorded yet.")
        self.assertIn("undo exactly what it changed", p.sessions.body)
        self.assertTrue(p.footer.text.startswith("Sessions are kept in "))
        self.assertEqual(p.cwd, os.path.expanduser("~"))
        self.assertEqual(p.drives, ["C:"])

    def test_sessions_are_listed_newest_first_with_what_they_hold(self):
        self.add_session("20261201-100000-a", command=["choco", "install", "7zip"], state="undone",
                         shadows_deleted=True, started=time.time() - 86400 * 3)
        self.add_session("20261205-100000-b", command=["npm", "install", "-g", "pnpm"], state="accepted",
                         shadows_deleted=True, started=time.time() - 86400)
        self.add_session("20261207-100000-c", **SAMPLE)
        app, p = self.page()
        self.assertEqual([i["cmd"] for i in p.sessions.items],
                         ["pip install x", "npm install -g pnpm", "choco install 7zip"])
        self.assertEqual([i["chip"] for i in p.sessions.items], ["holds a shadow copy", "kept", "undone"])
        self.assertIn("4 file changes", p.sessions.items[0]["meta"])   # counted as cleanroom list counts them
        self.assertIn("2 registry changes", p.sessions.items[0]["meta"])
        self.assertEqual(p.footer.text, "1 session still holds a shadow copy")
        self.assertEqual(p.footer.kind, "warn")

    def test_a_command_line_splits_the_way_windows_reads_it(self):
        self.assertEqual(cw.split_command('pip install "a b" c'), ["pip", "install", "a b", "c"])
        self.assertEqual(cw.split_command('  '), [])
        self.assertEqual(cw.split_command(r'"C:\Program Files\x.exe" /S'), [r"C:\Program Files\x.exe", "/S"])

    def test_record_with_no_command_asks_for_one(self):
        app, p = self.page()
        with mock.patch.object(cr, "record") as record:
            p.record()
        record.assert_not_called()
        self.assertIn("command", p.footer.text)


class SessionMetaTests(unittest.TestCase):

    def test_ran_is_the_commands_own_time(self):
        # The session starts before the Windows prompt and the shadow copy, so
        # ended - started said 9.4 s for a command that ran 3.8 s.
        s = {"started": 1796690697.5, "ended": 1796690706.9, "ran": 3.8, "exit_code": 0, "cwd": "C:\\Users\\x"}
        self.assertIn("ran 3.8 s, exit code 0", cw.session_meta(s))
        del s["ran"]   # a session recorded before ran was kept
        self.assertIn("ran 9.4 s, exit code 0", cw.session_meta(s))


class ConsoleDrawingTests(CleanTabCase):

    def test_inverse_backgrounds_and_bold_are_drawn(self):
        esc = "\x1b"
        for dark in (True, False):
            with self.subTest(dark=dark):
                app, p = self.page(dark=dark)
                th, c = app.th, p.console
                c.screen.feed(f"{esc}[7mpicked{esc}[0m {esc}[44mbg{esc}[0m {esc}[1;31mbold{esc}[0m plain")
                c.paint(700, 300)
                texts = {c.itemcget(i, "text"): c.itemcget(i, "fill") for i in c.find_all() if c.type(i) == "text"}
                blocks = [c.itemcget(i, "fill") for i in c.find_all() if c.type(i) == "rectangle"]
                self.assertEqual(texts["picked"], th["term_bg"])        # inverse: the console's ground as ink...
                self.assertIn(th["term_text"], blocks)                  # ...on a block of its text colour
                self.assertIn(th["ansi"][4], blocks)                    # a background colour gets its block
                self.assertEqual(texts["bold"], th["ansi"][9])          # bold red shows as bright red
                self.assertEqual(texts[" plain"], th["term_text"])
                app.close()


class RecordTests(CleanTabCase):

    def test_a_recording_runs_in_the_window_and_ends_on_its_record(self):
        gate = threading.Event()
        fake, seen = self.fake_record(["session", "asking", "starting", "recording", "run", "wait", "ended",
                                       "recorded"], gate)
        app, p = self.page()
        p.command.set("pip install x")
        with mock.patch.object(cr, "record", fake):
            p.record()
            self.wait(app, lambda: p.view == "recording" and FakePty.made)
            pty = FakePty.made[0]
            self.wait(app, lambda: "hello from the command" in "\n".join(p.console.screen.lines()))
            self.assertEqual(pty.cwd, p.cwd)
            p.console.send("y", "y")
            p.console.send("Return", "\r")
            self.assertEqual(pty.typed, [b"y", b"\r"])
            self.assertFalse(p.may_close_quietly())
            gate.set()
            self.wait(app, lambda: p.view == "session")
        self.assertEqual(seen["cmd"], ["pip", "install", "x"])
        self.assertEqual(seen["drives"], ["C:"])
        self.assertTrue(pty.closed)
        out = os.path.join(self.sessions, "20261207-120000-pip-install-x", "output.txt")
        with open(out, encoding="utf-8") as f:
            self.assertIn("hello from the command", f.read())
        self.assertEqual(p.session["id"], "20261207-120000-pip-install-x")
        self.assertEqual([r["sign"] for r in p.changes.items], ["~ file", "+ folder", "- file", "+ key", "+ value"])
        self.assertEqual(p.changes.items[1]["tail"], "+1 inside")
        self.assertEqual(p.chip, ("holds a shadow copy", "warn"))
        self.assertTrue(p.may_close_quietly())

    def test_stop_ends_the_command_and_keeps_what_it_did(self):
        gate = threading.Event()
        fake, _ = self.fake_record(["session", "asking", "starting", "recording", "run", "wait", "ended",
                                    "recorded"], gate)
        app, p = self.page()
        p.command.set("pip install x")
        with mock.patch.object(cr, "record", fake):
            p.record()
            self.wait(app, lambda: p.view == "recording")
            p.stop()
            self.wait(app, lambda: p.view == "session")
        self.assertIn("Stopped", p.ended_text)

    def test_saying_no_to_the_prompt_says_nothing_ran(self):
        fake, _ = self.fake_record(["session", "asking", "cancelled"])
        app, p = self.page()
        p.command.set("pip install x")
        with mock.patch.object(cr, "record", fake):
            p.record()
            self.wait(app, lambda: p.sessions.state == "declined")
        self.assertEqual(p.view, "start")
        self.assertEqual(p.sessions.title, "You said no to the Windows prompt.")
        self.assertEqual(p.sessions.action_label, "Try again")
        self.assertEqual(p.footer.text, "Nothing ran")
        self.assertEqual(os.listdir(self.sessions), [])

    def test_a_failed_recording_says_where_the_details_are(self):
        fake, _ = self.fake_record(["session", "asking", "starting", "recording", "run", "ended", "failed"])
        app, p = self.page()
        p.command.set("pip install x")
        with mock.patch.object(cr, "record", fake):
            p.record()
            self.wait(app, lambda: p.sessions.state == "error")
        self.assertEqual(p.view, "start")
        self.assertIn("no trace", p.sessions.body)
        self.assertIn("helper.log", p.sessions.body)

    def test_closing_while_recording_asks_first(self):
        gate = threading.Event()
        fake, _ = self.fake_record(["session", "asking", "starting", "recording", "run", "wait", "ended",
                                    "recorded"], gate)
        app, p = self.page()
        p.command.set("pip install x")
        with mock.patch.object(cr, "record", fake):
            p.record()
            self.wait(app, lambda: p.view == "recording")
            with mock.patch.object(cw.messagebox, "askyesno", return_value=False) as ask:
                self.assertFalse(p.may_close())
            ask.assert_called_once()
            gate.set()
            self.wait(app, lambda: p.view == "session")


class DoneTests(tw.ClickCase):
    def test_the_buttons_work_and_cost_nothing_to_draw_again(self):
        app = self.show()
        app.show_tab("cleanroom")
        p, pressed = app.pages["cleanroom"], []
        lst = p.changes
        p.set_view("session")
        lst.show_done("Undone", "", ["Checked"], [("Again", lambda: pressed.append("first")),
                                                  ("Close", lambda: pressed.append("second"))])
        app.root.update()
        lst.draw()
        for tag in ("done-Again", "done-Close"):
            self.click(lst, tag)
        self.assertEqual(pressed, ["first", "second"])
        commands = len(lst._tclCommands)
        for _ in range(20):
            lst.draw()
        self.assertEqual(len(lst._tclCommands), commands)


class SessionTests(CleanTabCase):

    def open(self, **fields):
        s = self.add_session("20261207-100000-pip-install-x", **dict(SAMPLE, **fields))
        app, p = self.page()
        p.open_session(s["id"])
        self.assertEqual(p.view, "session")
        return app, p

    def test_undo_lists_its_steps_first_and_warns_about_later_changes(self):
        app, p = self.open()
        plan = {"steps": [{"op": "remove_dir", "path": "C:\\p\\new"},
                          {"op": "restore_file", "path": "C:\\p\\c.json", "changed_since": True}]}
        with mock.patch.object(cr, "build_plan", return_value=plan):
            p.ask_undo()
        self.assertEqual(p.mode, "confirm")
        self.assertEqual([(r["sign"], r["path"]) for r in p.changes.items],
                         [("remove folder", "C:\\p\\new"), ("restore", "C:\\p\\c.json")])
        self.assertEqual(p.changes.items[1]["tail"], "changed since")
        self.assertIn("1 of these changed after the session", p.banner)
        self.assertEqual(p.first_button, "Undo 2 changes")
        p.key("escape")
        self.assertEqual(p.mode, "record")

    def test_undo_runs_then_checks_its_work(self):
        app, p = self.open()
        plan = {"steps": [{"op": "remove_dir", "path": "C:\\p\\new"}]}
        result = {"results": [{"what": "remove folder C:\\p\\new", "ok": True}]}

        def undone(sd, plan, keep_shadow=False):
            s = cr.read_json(os.path.join(sd, "session.json"))
            cr.write_json(os.path.join(sd, "session.json"), dict(s, state="undone", shadows_deleted=True))
            return result

        verified = {"problems": [], "checked": 6, "leftovers": [], "how": "journal",
                    "seconds_check": 0.1, "seconds_look": 0.2}
        with mock.patch.object(cr, "build_plan", return_value=plan), \
                mock.patch.object(cr, "run_undo", side_effect=undone) as run, \
                mock.patch.object(cr, "verify_session", return_value=verified):
            p.ask_undo()
            p.undo()
            self.wait(app, lambda: p.changes.state == "done")
        run.assert_called_once()
        self.assertEqual(p.changes.title, "The change is undone.")
        self.assertEqual(p.checks[0], "Every recorded change is back as it was.")
        self.assertIn("Nothing new", p.checks[1])
        self.assertIn("shadow copy is deleted", p.checks[2])
        self.assertEqual(p.chip, ("undone", "done"))

    def test_what_could_not_be_undone_is_said_at_the_end(self):
        app, p = self.open(unsupported=[{"path": "C:\\p\\moved in.txt", "reason": "made before the session started"}])
        plan = {"steps": [{"op": "remove_dir", "path": "C:\\p\\new"}]}
        result = {"results": [{"what": "remove folder C:\\p\\new", "ok": True}]}
        verified = {"problems": [], "checked": 6, "leftovers": [], "how": "journal",
                    "seconds_check": 0.1, "seconds_look": 0.2}
        with mock.patch.object(cr, "build_plan", return_value=plan), \
                mock.patch.object(cr, "run_undo", return_value=result), \
                mock.patch.object(cr, "verify_session", return_value=verified):
            p.ask_undo()
            p.undo()
            self.wait(app, lambda: p.changes.state == "done")
        self.assertIn("1 more can’t be undone", p.changes.body)
        self.assertIn("moved in.txt", p.changes.body)

    def test_saying_no_to_the_undo_prompt_changes_nothing(self):
        app, p = self.open()
        plan = {"steps": [{"op": "remove_dir", "path": "C:\\p\\new"}]}
        with mock.patch.object(cr, "build_plan", return_value=plan), \
                mock.patch.object(cr, "run_undo", side_effect=cr.Cancelled("no")):
            p.ask_undo()
            p.undo()
            self.wait(app, lambda: not p.busy)
        self.assertEqual(p.mode, "record")
        self.assertIn("nothing was undone", p.footer.text)
        self.assertEqual(p.footer.kind, "warn")

    def test_keep_deletes_the_shadow_copy_after_asking(self):
        app, p = self.open()

        def accepted(sd):
            s = cr.read_json(os.path.join(sd, "session.json"))
            cr.write_json(os.path.join(sd, "session.json"), dict(s, state="accepted", shadows_deleted=True))
            return {"ok": True}

        with mock.patch.object(cw.messagebox, "askyesno", return_value=True), \
                mock.patch.object(cr, "run_accept", side_effect=accepted):
            p.keep()
            self.wait(app, lambda: not p.busy)
        self.assertEqual(p.chip, ("kept", "plain"))
        self.assertEqual(p.footer.text, "Shadow copy deleted. The changes stay.")

    def test_with_its_shadow_copy_gone_a_session_cannot_be_undone(self):
        app, p = self.open(state="accepted", shadows_deleted=True)
        self.assertIsNone(p.first_button)
        with mock.patch.object(cr, "build_plan") as plan:
            p.ask_undo()
        plan.assert_not_called()
        self.assertEqual(p.mode, "record")

    def test_escape_goes_back_to_every_session(self):
        app, p = self.open()
        p.key("escape")
        self.assertEqual(p.view, "start")
        self.assertEqual(len(p.sessions.items), 1)

    def test_both_themes_draw_every_view(self):
        for dark in (True, False):
            s = self.add_session(f"20261207-10000{int(dark)}-x", **SAMPLE)
            app, p = self.page(dark=dark)
            for draw in (lambda: p.sessions.paint(700, 400), lambda: p.bar.paint(780),
                         lambda: (p.open_session(s["id"]), p.head.paint(780), p.changes.paint(700, 400),
                                  p.actions.paint(780))):
                draw()
            self.assertIn("pip install x", tw.texts(p.head))
            self.assertIn("Undo…", tw.texts(p.actions))


if __name__ == "__main__":
    unittest.main()
