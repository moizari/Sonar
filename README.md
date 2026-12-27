# <img src="docs/icon.png" width="40" alt=""> Sonar

[![CI](https://github.com/moizari/Sonar/actions/workflows/ci.yml/badge.svg)](https://github.com/moizari/Sonar/actions/workflows/ci.yml)
[![Release](docs/badges/release.svg)](https://github.com/moizari/Sonar/releases/latest)
[![License: MIT](docs/badges/license.svg)](LICENSE)

All-in-one Windows tools to find where things are on a PC, and to put things back the way they were.

- **regsearch** searches the whole registry for several words in one pass, 15 to 44 times faster than `reg query`. It also snapshots the registry and common folders and compares two snapshots, to show what an install or uninstall really left behind. It never writes to the registry.
- **cleanroom** runs one command (an installer, a `pip install`) under a kernel trace and records exactly which files and registry entries it changed. It can undo every one of those changes from a shadow copy, then check that nothing was missed.
- **filesearch** finds any file or folder on a drive by name in about 0.01 s, from an index built off the NTFS file table and kept current by the change journal.

All three also live in one window, with a tab for each. **Files** searches as you type, on the system drive or any other NTFS drive. **Registry** searches the registry, takes snapshots and compares them, and opens Registry Editor at any key it finds. **Clean room** records a command in a console inside the window, so you can answer its questions there, then lists what it changed and can undo it. The window opens with Ctrl+Alt+F or from a "Fast search here" right-click entry, follows the Windows light or dark setting (or stays with one), comes in seven sets of colours for each, and shows the same icons Explorer does. The commands work exactly as they do without it.

Plain Python, standard library only. No service, and nothing that stays running in the background. The one thing that runs by itself is a scheduled task that brings the file index up to date every 5 minutes and exits.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/window-dark.png">
  <img src="docs/window.png" alt="The Sonar window's Files tab searching C:\Program Files\Docker for docker desktop">
</picture>

## Why

Checking that an uninstall had really cleaned up after itself meant running `reg query /s` once per search term, and each run took about a minute. Finding a file by name meant `dir /s`, which took a minute and a half. The tools grew from there: a faster search first, then a way to see exactly what one install changed, then a way to undo it.

## Install

1. Download **Source code (zip)** from the [latest release](https://github.com/moizari/Sonar/releases/latest) and unzip it.
2. Double-click **Setup.cmd**.

Setup copies Sonar to `%LOCALAPPDATA%\Programs\Sonar`, adds it to the Start menu with the shortcut Ctrl+Alt+F, adds "Fast search here" to the right-click menu, lists it in Installed apps, adds the scheduled task that keeps the file index current, and opens it. Everything is for your account only, so it needs no administrator rights. Running Setup.cmd from a newer download updates Sonar in place.

Sonar brings its own Python, so nothing needs to be installed first. Setup downloads the official Python 3.15.2 ZIP from python.org (about 37 MB), uses it only if it matches python.org's checksum, and unpacks it inside Sonar's folder. It is Sonar's alone: it is not added to `PATH` or to Installed apps, and any other Python on the PC is left as it is. On a clean Windows the whole setup took 15 seconds.

To remove Sonar, use Settings, Apps, Installed apps, Sonar, Uninstall, or double-click **Uninstall.cmd**. It closes Sonar if it is open and removes Sonar with the Python inside its folder, its shortcuts, its scheduled task, and its index, snapshots and Clean room recordings. Nothing outside Sonar is touched. If Clean room still keeps a shadow copy of a drive, Windows asks for permission to delete it, once for each recording that kept one.

## Quick start

To use the commands without installing, you need Windows 10 or 11 and Python 3.10 or newer (the tests pass on 3.10 to 3.15). Clone the repo, or download the ZIP from the [latest release](https://github.com/moizari/Sonar/releases/latest) and unzip it, then run the tools from its folder or add the folder to `PATH`.

```powershell
git clone https://github.com/moizari/Sonar.git
cd Sonar

# registry
.\regsearch.cmd spandrel esrgan einops         # any of these words, in names and data
.\regsearch.cmd snap before                    # ... install or uninstall something ...
.\regsearch.cmd diff before                    # what changed since the snapshot

# record and undo one command (asks for administrator rights)
.\cleanroom.cmd run -- pip install some-package
.\cleanroom.cmd show
.\cleanroom.cmd undo

# files
.\filesearch.cmd build                         # once; asks for administrator rights
.\filesearch.cmd notepad.exe
.\filesearch.cmd "date sheet" --kind documents  # a phrase, best match first
.\filesearch.cmd here C:\Tools                 # the Sonar window, opened on a folder
.\filesearch.cmd shell-install                 # optional: Ctrl+Alt+F and a right-click entry
```

Run a tool with no arguments, or with `--help`, to see everything it does. Results go to stdout and the summary to stderr, so `.\filesearch.cmd *.gguf > models.txt` saves just the paths. Indexes, snapshots and sessions are kept in `%LOCALAPPDATA%\Sonar`.

## Numbers

Measured on a 6-core Windows 11 desktop: `HKLM\SOFTWARE` held 520,000 keys and 806,000 values, and C: held 1.5 million files and folders.

| Task | Windows' own tool | Sonar |
|---|---:|---:|
| Registry search, one term, `HKLM\SOFTWARE` | `reg query /s`: 61.4 s | 4.2 s |
| Registry search, three terms | `reg query` three times: 183.5 s | 4.2 s (one pass) |
| Registry search from the saved index | | 0.7 s |
| Find `notepad.exe` anywhere on C: | `dir /s /b`: 98.8 s | 0.01 s (0.15 s including Python start-up) |
| Find `python` anywhere on C: (44,827 matches) | | 0.10 s |
| Build the file index | | about 23 s, once (16.4 s for the names, about 7 s for the full-text index) |
| Record a test install (27 file and registry changes) | | all 27 recorded exactly, all 27 undone |

Both registry searches found the same 4,011 matches for `python`. Memory when no command is running is 0 MB for all three tools. The scripts in [`bench/`](bench) reproduce the timings.

## How it works

**regsearch** walks the registry in worker processes rather than threads (12 threads were slower than 1, because each registry call is tiny and the threads fight over Python's GIL). An idle worker takes over part of a busy worker's subtree, so one huge key like `HKLM\SOFTWARE\Classes` doesn't hold up the end. Snapshots are SQLite files. A diff folds a new key or folder with everything under it into one line, so a 300-file package reads as one change. [More in docs/regsearch.md](docs/regsearch.md)

**cleanroom** has an elevated helper take a Volume Shadow Copy, copy the registry and start an ETW trace of file, registry and process events. Your command then runs as you, inside a job object, so every child process is followed too. Afterwards only events from that process tree are kept, and each touched file and key is compared with those copies, so files that were only read don't count. Undo restores from the shadow copy and only ever touches what is in the record. The trace is read with `ctypes` calls to the Windows trace and TDH APIs, so no .NET or third-party package is involved. [More in docs/cleanroom.md](docs/cleanroom.md)

**filesearch** reads every name on the drive with `FSCTL_QUERY_FILE_LAYOUT`, including every hard link, so `System32\notepad.exe` is found even though its main name is in `WinSxS`. The names go into SQLite with an FTS5 trigram index. Each search first replays the NTFS change journal from where the last one stopped, which needs no administrator rights, so results match the disk as it is now. When the journal no longer reaches back far enough, the gap is filled from the folders that changed since, also without administrator rights. The window asks the Windows shell for each result's icon on a separate thread, so programs and shortcuts show their own icons and typing never waits. [More in docs/filesearch.md](docs/filesearch.md)

## What it changes on your PC

- **regsearch** only reads the registry. Its snapshots and index are files in `%LOCALAPPDATA%\Sonar`.
- **filesearch** keeps its index in the same folder. `shell-install` adds the right-click entry (under `HKCU\Software\Classes`) and a Start menu shortcut, for your account only, and `shell-uninstall` removes both. `keep-current on` (which Setup runs) adds a scheduled task that runs as you, and `keep-current off` removes it.
- **cleanroom** takes a shadow copy of C: for each session. It uses disk space until `cleanroom undo` or `cleanroom accept` deletes it. Undo touches only what is in the session's record, and first copies anything it removes or overwrites into the session's folder.

Uninstall.cmd removes all of it. Without it, to remove Sonar completely, run `filesearch shell-uninstall` and `filesearch keep-current off`, run `cleanroom accept` for any session that `cleanroom list` shows with a shadow copy, then delete the Sonar folder and `%LOCALAPPDATA%\Sonar`.

## Project layout

```
regsearch.cmd, cleanroom.cmd, filesearch.cmd    launchers
Setup.cmd, Uninstall.cmd                         install Sonar with its own Python, and remove both
src/
  regsearch.py          registry search, snapshots and diff
  cleanroom.py          record and undo one command
  etw.py                reads ETW trace files (used by cleanroom)
  hivefile.py           reads a copy of the registry (used by cleanroom)
  filesearch.py         file index, change journal, right-click entry
  filerepair.py         fills a gap in the file index without administrator rights
  filesearch_window.py  the Sonar window, its tabs and the Files tab
  looks.py              the window's sets of colours, and which one is picked
  regsearch_window.py   the Registry tab
  words.py              what counts as a match, and which matches come first
  cleanroom_window.py   the Clean room tab
  console.py            a console inside the window (ConPTY), for the Clean room tab
  shellicon.py          the icon Windows shows for a file, as a PNG
  sonar_setup.py        what Setup.cmd and Uninstall.cmd run with Sonar's Python
  sonar.ico             icon for the window and the right-click entry
  fonts/                the window's four fonts, with their licenses
tests/                  unit tests (none need administrator rights)
bench/                  timing scripts behind the numbers above
docs/                   design notes and measurements for each tool
```

## Tests

```powershell
python -m unittest discover tests
```

Most tests run against fakes: a registry held in a dict, file-table and change-journal records built in memory, and a small made-up drive. They cover matching, snapshot diffs, rebuilding key names from trace events, journal replay (renames, moves, deletes, hard links, and a journal that has moved past the index), filling the gap that leaves, and searching through the full-text index against a plain scan. A few use the real machine without changing it: they read part of the real registry, read the real change journal, list a temporary folder by file ID, and add and remove a test key under `HKCU\Software\sonar-selftest`. One test fails if `regsearch.py` ever calls a registry function that writes.

The window's tests open it hidden, on the same fakes, and drive each tab the way a click or a key would. In the Clean room tab's tests the elevated helper and the command's console are stand-ins, so nothing asks for administrator rights. The commands' own output and exit codes are pinned by tests, so the window can't change them.

## Limits

- Windows only. There is no macOS or Linux version: neither has a registry, and the file index, the recording and the undo are built on NTFS, ETW and Volume Shadow Copy, which only Windows has.
- File search needs an NTFS drive.
- cleanroom follows the command's own processes. Work handed to a Windows service, such as an `.msi` install running inside the Windows Installer service, is not in its record. `cleanroom verify --everywhere` and `regsearch diff` show what it misses.
- The change journal on a busy system drive can reach back only minutes. The scheduled task catches up every 5 minutes, and fills any gap by reading the folders that changed since, which takes about half a minute. Until then every search names the time that may be wrong. Folders only an administrator can open, nearly all of them Windows' own, wait for the next `filesearch build`.

## License

[MIT](LICENSE). The fonts in `src/fonts`, [Space Grotesk](https://github.com/floriankarsten/space-grotesk), [JetBrains Mono](https://github.com/JetBrains/JetBrainsMono), [Bricolage Grotesque](https://github.com/ateliertriay/bricolage) and [Inter Tight](https://github.com/rsms/inter-tight), are under the SIL Open Font License 1.1, and each one's license text sits next to it.
