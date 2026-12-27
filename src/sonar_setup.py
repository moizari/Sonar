"""sonar_setup: installs Sonar for the current user, or removes it again. Part of Sonar.

Setup.cmd unpacks Sonar's own Python into %LOCALAPPDATA%\\Programs\\Sonar\\python and
runs this with it; Uninstall.cmd runs it with that same Python.

    sonar_setup install      copy Sonar next to its Python, add the Start menu entry,
                             Ctrl+Alt+F and the right-click entry, list it in Installed
                             apps, and open the window
    sonar_setup uninstall    remove all of that, the scheduled task, and the saved
                             index, snapshots and Clean room recordings. Uninstall.cmd
                             deletes the folder itself afterwards, once this Python has exited.

Everything is for the current account only, so no administrator rights are needed,
except to let go of a shadow copy Clean room still keeps (one Windows prompt each).
"""

from __future__ import annotations

import filecmp
import json
import os
import shutil
import subprocess
import sys
import time
import winreg

SOURCE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the folder Setup.cmd is in
LOCAL = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
TARGET = os.path.join(LOCAL, "Programs", "Sonar")
DATA_DIR = os.path.join(LOCAL, "Sonar")
START_MENU_LNK = os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Sonar.lnk")
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Sonar"
HKCU = winreg.HKEY_CURRENT_USER

# What an installed copy holds besides its Python: the program, its launchers and
# its license. Tests, benchmarks and the README's pictures stay in the download.
FILES = ["Setup.cmd", "Uninstall.cmd", "filesearch.cmd", "regsearch.cmd", "cleanroom.cmd", "LICENSE", "README.md"]
FOLDERS = ["src"]
SKIP = {"__pycache__"}


class SetupError(Exception):
    """A problem the person running setup can act on. The text says what to do."""


def same_folder(a, b):
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def unblock(path):
    """Drops the "downloaded from the internet" mark Windows puts on files from a ZIP."""
    try:
        os.remove(path + ":Zone.Identifier")
    except OSError:
        pass


def app_files(source=SOURCE):
    """Relative paths of every file an installed copy needs, from the source folder."""
    out = [f for f in FILES if os.path.isfile(os.path.join(source, f))]
    for folder in FOLDERS:
        for root, dirs, files in os.walk(os.path.join(source, folder)):
            dirs[:] = sorted(d for d in dirs if d not in SKIP)
            for f in sorted(files):
                out.append(os.path.relpath(os.path.join(root, f), source))
    return out


def copy_app(source=SOURCE, target=TARGET):
    """Copies Sonar into target, or updates the copy already there. Files that
    are already the same are left alone, so an open Sonar window (which keeps its
    fonts open) only matters when a font really changed. Files an older version
    had and this one does not are removed. Returns the number of files copied."""
    if same_folder(source, target):
        return 0
    wanted = app_files(source)
    copied = 0
    for rel in wanted:
        src, dst = os.path.join(source, rel), os.path.join(target, rel)
        if os.path.exists(dst) and filecmp.cmp(src, dst, shallow=False):
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            shutil.copy2(src, dst)
        except PermissionError:
            raise SetupError("A Sonar window is open, so its files cannot be replaced. "
                             "Close Sonar and run Setup again.") from None
        unblock(dst)
        copied += 1
    keep = {os.path.normcase(r) for r in wanted}
    for folder in FOLDERS:
        for root, _, files in os.walk(os.path.join(target, folder)):
            for f in files:
                rel = os.path.relpath(os.path.join(root, f), target)
                if os.path.normcase(rel) not in keep and SKIP.isdisjoint(rel.split(os.sep)):
                    try:
                        os.remove(os.path.join(target, rel))
                    except OSError:
                        pass
    return copied


def folder_size(path):
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def read_values(root, key):
    """All values of one registry key as a dict, or {} when it is not there."""
    out = {}
    try:
        with winreg.OpenKey(root, key) as k:
            for i in range(winreg.QueryInfoKey(k)[1]):
                name, value, _ = winreg.EnumValue(k, i)
                out[name] = value
    except OSError:
        pass
    return out


def register(target=TARGET, root=HKCU, key=UNINSTALL_KEY):
    """Lists Sonar in Settings, Installed apps. Its Uninstall button runs Uninstall.cmd."""
    comspec = os.environ.get("COMSPEC", r"C:\Windows\System32\cmd.exe")
    uninstall = os.path.join(target, "Uninstall.cmd")
    values = {
        "DisplayName": "Sonar",
        "DisplayIcon": os.path.join(target, "src", "sonar.ico"),
        "Publisher": "Moiz Ari",
        "InstallLocation": target,
        # cmd's own quoting: /c takes everything after it, outer quotes and all.
        # /yes, because Settings has already asked.
        "UninstallString": f'"{comspec}" /c ""{uninstall}" /yes"',
        "URLInfoAbout": "https://github.com/moizari/Sonar",
        "InstallDate": time.strftime("%Y%m%d"),
    }
    with winreg.CreateKeyEx(root, key, 0, winreg.KEY_WRITE) as k:
        for name, value in values.items():
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)
        winreg.SetValueEx(k, "EstimatedSize", 0, winreg.REG_DWORD, folder_size(target) // 1024)
        winreg.SetValueEx(k, "NoModify", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(k, "NoRepair", 0, winreg.REG_DWORD, 1)


def unregister(root=HKCU, key=UNINSTALL_KEY):
    try:
        winreg.DeleteKey(root, key)
        return True
    except FileNotFoundError:
        return False


def held_shadow_copies(data_dir=DATA_DIR):
    """Clean room recordings that still keep a shadow copy of a drive. Each one
    holds disk space until it is undone or kept."""
    sessions = os.path.join(data_dir, "cleanroom")
    out = []
    if not os.path.isdir(sessions):
        return out
    for name in sorted(os.listdir(sessions)):
        p = os.path.join(sessions, name, "session.json")
        try:
            with open(p, encoding="utf-8") as f:
                s = json.load(f)
        except (OSError, ValueError):
            continue
        if s.get("shadows") and not s.get("shadows_deleted"):
            out.append(name)
    return out


def close_sonar_windows(folder):
    """Ends the Sonar windows (pythonw) running from folder, so their files and
    fonts can be deleted. Returns how many it ended."""
    script = ("$d = $env:SONAR_DIR.ToLower(); $n = 0; "
              "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" | "
              "Where-Object { $_.CommandLine -and $_.CommandLine.ToLower().Contains($d) } | "
              "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; $n++ }; $n")
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                       env=dict(os.environ, SONAR_DIR=os.path.abspath(folder)),
                       capture_output=True, text=True, creationflags=0x08000000)  # CREATE_NO_WINDOW
    try:
        return int(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return 0


def run_tool(folder, tool, *args):
    """Runs one of Sonar's own commands from folder with this Python."""
    r = subprocess.run([sys.executable, os.path.join(folder, "src", tool), *args],
                       capture_output=True, text=True, errors="replace")
    return r.returncode, (r.stdout + r.stderr).strip()


def say(text=""):
    print("  " + text if text else "", flush=True)


def install(source=SOURCE, target=TARGET):
    from_download = not same_folder(source, target)
    if from_download:
        say(f"Copying Sonar to {target}")
        copy_app(source, target)
    rc, out = run_tool(target, "filesearch.py", "shell-install")
    if rc:
        raise SetupError("Could not add the Start menu entry and the right-click entry:\n  " + out)
    say("Added Sonar to the Start menu. Press Ctrl+Alt+F anywhere to open it.")
    say('Added "Fast search here" to the right-click menu of folders and drives.')
    rc, _ = run_tool(target, "filesearch.py", "keep-current", "on")
    if rc:   # Sonar works without it: the window catches up when it opens
        say("Could not add the scheduled task that keeps the file index current.")
    else:
        say("The file index now keeps itself current, every 5 minutes. To turn that off,")
        say("run: filesearch keep-current off")
    register(target)
    say("Added Sonar to Installed apps, so it can be removed from Settings.")
    say()
    say("Sonar is installed and opening now. The first time, it offers to build its")
    say("file index, which takes about 30 seconds and one Windows prompt.")
    if from_download:
        say("You can delete the folder you downloaded. To remove Sonar later, use")
        say("Settings, Apps, Installed apps, Sonar, Uninstall.")
    if os.path.exists(START_MENU_LNK):
        os.startfile(START_MENU_LNK)
    return 0


def uninstall(target=TARGET, data_dir=DATA_DIR, root=HKCU, key=UNINSTALL_KEY):
    held = held_shadow_copies(data_dir)
    if held:
        say(f"Clean room still keeps a copy of your drive for {len(held)} "
            f"recording{'s' if len(held) > 1 else ''}. Letting go of "
            f"{'them' if len(held) > 1 else 'it'} needs your OK in a Windows prompt.")
        for name in held:
            rc, out = run_tool(target, "cleanroom.py", "accept", name)
            if rc:
                raise SetupError("Clean room's copy of your drive was not deleted, so Sonar was left in place:\n  "
                                 + out + "\n  Run Uninstall again and choose Yes in the Windows prompt.")
        say("Deleted the drive copies. The changes those recordings saw stay as they are.")
    run_tool(target, "filesearch.py", "keep-current", "off")  # first, so it can't start again. Fine if never on
    if close_sonar_windows(target):   # a catch-up under way too
        say("Closed the Sonar window.")
    rc, out = run_tool(target, "filesearch.py", "shell-uninstall")
    if rc:
        raise SetupError("Could not remove the Start menu entry and the right-click entry:\n  " + out)
    say("Removed the Start menu entry, Ctrl+Alt+F and the right-click entry.")
    if os.path.isdir(data_dir):
        shutil.rmtree(data_dir, ignore_errors=True)
        say("Deleted the file index, snapshots and Clean room recordings.")
    unregister(root, key)
    say("Removed Sonar from Installed apps.")
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        if argv == ["install"]:
            return install()
        if argv == ["uninstall"]:
            return uninstall()
    except SetupError as e:
        say()
        say(str(e))
        return 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
