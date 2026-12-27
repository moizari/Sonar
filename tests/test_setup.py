"""Tests for sonar_setup (what Setup.cmd and Uninstall.cmd run). Run from the repo root:
python -m unittest discover tests

Files are copied between temporary folders, and registry values go under a test
key, HKCU\\Software\\sonar-selftest\\setup, removed afterwards. Nothing is installed.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
import urllib.request
import winreg
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "src"))
import sonar_setup as ss  # noqa: E402

HKCU = winreg.HKEY_CURRENT_USER
TEST_BASE = r"Software\sonar-selftest\setup"


def write(path, text="x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def delete_tree(root, key):
    try:
        with winreg.OpenKey(root, key) as k:
            subs = [winreg.EnumKey(k, i) for i in range(winreg.QueryInfoKey(k)[0])]
    except FileNotFoundError:
        return
    for s in subs:
        delete_tree(root, key + "\\" + s)
    winreg.DeleteKey(root, key)


def fake_sonar(folder):
    for f in ss.FILES:
        write(os.path.join(folder, f), f)
    for f in ("filesearch.py", "sonar_setup.py", "cleanroom.py", r"fonts\a.ttf"):
        write(os.path.join(folder, "src", f), f)
    write(os.path.join(folder, "src", "__pycache__", "filesearch.cpython-315.pyc"), "compiled")
    write(os.path.join(folder, "tests", "test_x.py"))


class Files(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sonar-setup-")
        self.source = os.path.join(self.tmp, "Sonar-1.2.0")
        self.target = os.path.join(self.tmp, "Programs", "Sonar")
        fake_sonar(self.source)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_app_files_leaves_out_tests_and_compiled_files(self):
        files = ss.app_files(self.source)
        self.assertIn("Setup.cmd", files)
        self.assertIn("Uninstall.cmd", files)
        self.assertIn(os.path.join("src", "fonts", "a.ttf"), files)
        self.assertFalse([f for f in files if "__pycache__" in f or f.startswith("tests")])

    def test_copy_then_update_copies_only_what_changed(self):
        n = ss.copy_app(self.source, self.target)
        self.assertEqual(n, len(ss.app_files(self.source)))
        self.assertEqual(ss.copy_app(self.source, self.target), 0)
        write(os.path.join(self.source, "src", "filesearch.py"), "new")
        self.assertEqual(ss.copy_app(self.source, self.target), 1)
        with open(os.path.join(self.target, "src", "filesearch.py"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "new")

    def test_update_removes_files_the_new_version_dropped(self):
        ss.copy_app(self.source, self.target)
        write(os.path.join(self.target, "src", "old_module.py"))
        ss.copy_app(self.source, self.target)
        self.assertFalse(os.path.exists(os.path.join(self.target, "src", "old_module.py")))
        self.assertTrue(os.path.exists(os.path.join(self.target, "src", "filesearch.py")))

    def test_update_leaves_sonars_python_alone(self):
        write(os.path.join(self.target, "python", "python.exe"), "python")
        ss.copy_app(self.source, self.target)
        self.assertTrue(os.path.exists(os.path.join(self.target, "python", "python.exe")))

    def test_copies_lose_the_downloaded_from_the_internet_mark(self):
        src = os.path.join(self.source, "Setup.cmd")
        with open(src + ":Zone.Identifier", "w") as f:
            f.write("[ZoneTransfer]\nZoneId=3\n")
        ss.copy_app(self.source, self.target)
        self.assertFalse(os.path.exists(os.path.join(self.target, "Setup.cmd") + ":Zone.Identifier"))

    def test_running_from_the_installed_copy_copies_nothing(self):
        ss.copy_app(self.source, self.target)
        self.assertEqual(ss.copy_app(self.target, self.target), 0)

    def test_an_open_window_holding_a_file_gives_a_plain_message(self):
        with mock.patch.object(ss.shutil, "copy2", side_effect=PermissionError):
            with self.assertRaises(ss.SetupError) as e:
                ss.copy_app(self.source, self.target)
        self.assertIn("Close Sonar", str(e.exception))

    def test_held_shadow_copies(self):
        data = os.path.join(self.tmp, "data")
        sessions = {"a-kept": {"shadows": {"C:": {"id": "x"}}},
                    "b-accepted": {"shadows": {"C:": {"id": "y"}}, "shadows_deleted": True},
                    "c-no-shadow": {"shadows": {}}}
        for name, s in sessions.items():
            write(os.path.join(data, "cleanroom", name, "session.json"), json.dumps(s))
        write(os.path.join(data, "cleanroom", "d-broken", "session.json"), "{not json")
        self.assertEqual(ss.held_shadow_copies(data), ["a-kept"])
        self.assertEqual(ss.held_shadow_copies(os.path.join(self.tmp, "none")), [])


class CloseWindows(unittest.TestCase):
    def test_ends_only_pythonw_processes_running_from_the_folder(self):
        pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        if not os.path.exists(pythonw):
            self.skipTest("no pythonw.exe next to this Python")
        tmp = tempfile.mkdtemp(prefix="sonar-setup-")
        self.addCleanup(shutil.rmtree, tmp, True)
        ours = os.path.join(tmp, "Sonar")
        other = os.path.join(tmp, "Other")
        sleep = "import time; time.sleep(60)"
        a = subprocess.Popen([pythonw, "-c", sleep, os.path.join(ours, "src", "filesearch.py")])
        b = subprocess.Popen([pythonw, "-c", sleep, os.path.join(other, "src", "filesearch.py")])
        self.addCleanup(b.kill)
        self.addCleanup(a.kill)
        time.sleep(0.5)
        self.assertEqual(ss.close_sonar_windows(ours), 1)
        self.assertIsNotNone(a.wait(10))
        self.assertIsNone(b.poll())


class Registry(unittest.TestCase):
    def setUp(self):
        self.key = TEST_BASE + r"\Uninstall\Sonar"
        self.tmp = tempfile.mkdtemp(prefix="sonar-setup-")

    def tearDown(self):
        delete_tree(HKCU, r"Software\sonar-selftest")
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_register_lists_sonar_with_an_uninstall_command(self):
        ss.register(self.tmp, root=HKCU, key=self.key)
        v = ss.read_values(HKCU, self.key)
        self.assertEqual(v["DisplayName"], "Sonar")
        self.assertEqual(v["InstallLocation"], self.tmp)
        self.assertIn('""' + os.path.join(self.tmp, "Uninstall.cmd") + '" /yes"', v["UninstallString"])
        self.assertEqual(v["NoModify"], 1)
        self.assertTrue(ss.unregister(HKCU, self.key))
        self.assertFalse(ss.unregister(HKCU, self.key))
        self.assertEqual(ss.read_values(HKCU, self.key), {})


class InstallAndUninstall(unittest.TestCase):
    """The whole of install and uninstall, with Sonar's own commands stubbed out."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sonar-setup-")
        self.source = os.path.join(self.tmp, "Download", "Sonar")
        self.target = os.path.join(self.tmp, "Programs", "Sonar")
        self.data = os.path.join(self.tmp, "Data")
        self.key = TEST_BASE + r"\Uninstall\Sonar"
        fake_sonar(self.source)
        write(os.path.join(self.data, "files-C.db"), "index")
        self.calls = []
        self.closed = []
        self.tool_rc = {}

        def run_tool(folder, tool, *args):
            self.calls.append((folder, tool) + args)
            return self.tool_rc.get((tool,) + args[:1], 0), ""
        real_register = ss.register
        patches = [mock.patch.object(ss, "run_tool", run_tool),
                   mock.patch.object(ss, "close_sonar_windows", lambda folder: self.closed.append(folder) or 0),
                   mock.patch.object(ss, "register",
                                     lambda target: real_register(target, root=HKCU, key=self.key)),
                   mock.patch.object(ss, "START_MENU_LNK", os.path.join(self.tmp, "none.lnk")),
                   mock.patch.object(ss, "say", lambda text="": None)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        delete_tree(HKCU, r"Software\sonar-selftest")
        shutil.rmtree(self.tmp, ignore_errors=True)

    def uninstall(self):
        return ss.uninstall(self.target, self.data, HKCU, self.key)

    def test_install_copies_adds_shortcuts_and_lists_sonar(self):
        self.assertEqual(ss.install(self.source, self.target), 0)
        self.assertTrue(os.path.exists(os.path.join(self.target, "src", "sonar_setup.py")))
        self.assertIn((self.target, "filesearch.py", "shell-install"), self.calls)
        self.assertEqual(ss.read_values(HKCU, self.key)["DisplayName"], "Sonar")

    def test_install_keeps_the_index_current_and_goes_on_without_it(self):
        ss.install(self.source, self.target)
        self.assertIn((self.target, "filesearch.py", "keep-current", "on"), self.calls)
        self.tool_rc[("filesearch.py", "keep-current")] = 1
        self.assertEqual(ss.install(self.source, self.target), 0)
        self.assertEqual(ss.read_values(HKCU, self.key)["DisplayName"], "Sonar")

    def test_uninstall_stops_the_task_before_closing_what_runs(self):
        ss.install(self.source, self.target)
        with mock.patch.object(ss, "close_sonar_windows", lambda folder: self.calls.append("close") or 0):
            self.uninstall()
        self.assertLess(self.calls.index((self.target, "filesearch.py", "keep-current", "off")),
                        self.calls.index("close"))

    def test_a_failed_shortcut_install_stops_setup(self):
        self.tool_rc[("filesearch.py", "shell-install")] = 1
        with self.assertRaises(ss.SetupError):
            ss.install(self.source, self.target)
        self.assertEqual(ss.read_values(HKCU, self.key), {})

    def test_uninstall_removes_shortcuts_task_data_and_the_listing(self):
        ss.install(self.source, self.target)
        self.assertEqual(self.uninstall(), 0)
        self.assertEqual(self.closed, [self.target])
        self.assertIn((self.target, "filesearch.py", "shell-uninstall"), self.calls)
        self.assertIn((self.target, "filesearch.py", "keep-current", "off"), self.calls)
        self.assertFalse(os.path.exists(self.data))
        self.assertEqual(ss.read_values(HKCU, self.key), {})
        # the folder itself, with the Python running this, is Uninstall.cmd's to delete
        self.assertTrue(os.path.exists(self.target))

    def test_uninstall_lets_go_of_clean_room_shadow_copies_first(self):
        ss.install(self.source, self.target)
        write(os.path.join(self.data, "cleanroom", "s1", "session.json"), '{"shadows": {"C:": {"id": "x"}}}')
        self.uninstall()
        self.assertIn((self.target, "cleanroom.py", "accept", "s1"), self.calls)
        self.assertFalse(os.path.exists(self.data))

    def test_a_declined_prompt_leaves_sonar_in_place(self):
        ss.install(self.source, self.target)
        write(os.path.join(self.data, "cleanroom", "s1", "session.json"), '{"shadows": {"C:": {"id": "x"}}}')
        self.tool_rc[("cleanroom.py", "accept")] = 1
        with self.assertRaises(ss.SetupError):
            self.uninstall()
        self.assertTrue(os.path.exists(self.data))
        self.assertEqual(ss.read_values(HKCU, self.key)["DisplayName"], "Sonar")
        self.assertNotIn((self.target, "filesearch.py", "shell-uninstall"), self.calls)


class Scripts(unittest.TestCase):
    """Setup.cmd and Uninstall.cmd, checked as text."""

    def read(self, name):
        with open(os.path.join(REPO, name), "rb") as f:
            return f.read()

    def test_windows_line_endings(self):
        # cmd can miss a label in a file with bare LF line endings
        for name in ("Setup.cmd", "Uninstall.cmd"):
            data = self.read(name)
            self.assertEqual(data.count(b"\n"), data.count(b"\r\n"), name)

    def test_every_label_jumped_to_exists(self):
        for name in ("Setup.cmd", "Uninstall.cmd"):
            text = self.read(name).decode("ascii")
            labels = set(re.findall(r"^:(\w+)", text, re.M))
            for target in re.findall(r"(?:goto|call) :(\w+)", text):
                self.assertIn(target, labels, f"{name}: no label :{target}")

    def pinned(self):
        text = self.read("Setup.cmd").decode("ascii")
        version = re.search(r'set "PYVER=(3\.\d+\.\d+)"', text).group(1)
        pairs = re.findall(r'set "PYZIP=python-%PYVER%-(\w+)\.zip"\s+set "PYSHA=([0-9a-f]+)"', text)
        return version, dict(pairs)

    def test_a_checksum_for_each_build(self):
        version, sums = self.pinned()
        self.assertEqual(set(sums), {"amd64", "arm64", "win32"})
        for arch, sha in sums.items():
            self.assertRegex(sha, r"^[0-9a-f]{64}$", arch)

    def test_checksums_match_python_org(self):
        """Needs the internet; skipped without it."""
        version, sums = self.pinned()
        published = {}
        url = "https://www.python.org/ftp/python/index-windows.json"
        for _ in range(5):  # the index comes in pages, newest first
            try:
                with urllib.request.urlopen(url, timeout=15) as r:
                    index = json.load(r)
            except OSError as e:
                self.skipTest(f"python.org not reachable: {e}")
            for v in index["versions"]:
                if v.get("sort-version") == version and v.get("company") == "PythonCore":
                    published[v["url"].rsplit("/", 1)[1]] = v["hash"]["sha256"]
            if published or not index.get("next"):
                break
            url = urllib.parse.urljoin(url, index["next"])
        for arch, sha in sums.items():
            self.assertEqual(published.get(f"python-{version}-{arch}.zip"), sha, arch)


if __name__ == "__main__":
    unittest.main()
