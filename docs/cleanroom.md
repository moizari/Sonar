# cleanroom

`regsearch diff` shows what changed on the whole PC, noise included. cleanroom answers a narrower question exactly: what did this one command change, and can all of it be put back?

```powershell
cleanroom run -- pip install some-package
cleanroom show
cleanroom undo
```

| What | Command |
|---|---|
| Run a command and record everything it changes | `cleanroom run -- <command and its arguments>` |
| Also shadow-copy another drive (repeatable) | `cleanroom run --drive D: -- <command>` |
| Keep the raw trace file for a closer look | `cleanroom run --keep-trace -- <command>` |
| List sessions and their state | `cleanroom list` |
| Show what the last session changed (`--all` for every line) | `cleanroom show` |
| Put everything back (shows the full list and asks first) | `cleanroom undo` |
| The same without asking, or keeping the shadow copy | `cleanroom undo --yes`, `cleanroom undo --keep-shadow` |
| Check a session's changes are all reverted | `cleanroom verify` |
| The same, and list every file any program created on C: during the session | `cleanroom verify --everywhere` |
| Keep the changes and delete the shadow copy | `cleanroom accept` |

Every command takes a session name in place of "the last session", or the start of one when no other session's name starts the same way. Sessions are kept in `%LOCALAPPDATA%\Sonar\cleanroom`, one small folder each: the record, plus a backup of anything undo removed.

## Administrator rights

Recording uses two things only an administrator can start: kernel event tracing (ETW) and a Volume Shadow Copy. So `run`, `undo` and `accept` each show the Windows consent prompt once. Declining it ends the command with nothing recorded or changed. `show`, `list` and `verify` need no prompt.

Only a small helper process runs elevated. The recorded command runs as the current user, exactly as if it had been typed, so it can't do more than it normally could.

## In the window

The Sonar window's **Clean room** tab does the same, with a console of its own. Type the command and press **Record**. Under the box, **Runs in** picks the folder it runs in (your user folder unless you change it) and **+ drive** adds other drives to the shadow copy, like `--drive`. Windows asks for administrator rights once, then the command runs in a console inside the tab, as you, so an installer's questions can be answered there (Ctrl+V pastes). **Stop recording** ends the command and everything it started, as Ctrl+C does at `cleanroom run`, and keeps what happened until then. Everything the command printed is kept as `output.txt` in the session folder.

When it ends, the tab shows what the command changed, as `show` does, and Enter on a line opens it: Explorer for a file, Registry Editor for a key. **Undo…** lists every step first and marks any that changed since the session, and nothing runs until a second click. Afterwards it checks the result, as `verify` does. **Keep changes** deletes the shadow copy after asking, like `accept`. Every session is listed with whether it still holds a shadow copy. Closing the window during a recording asks first, and the record then stops there.

The console is a Windows pseudo console (ConPTY, Windows 10 1809 and later), read by `console.py`. The command is started suspended inside cleanroom's job object, exactly as `cleanroom run` starts it, so the record is the same either way.

## How it works

1. **Before.** The helper takes a shadow copy of C: (a few seconds), then copies the registry as it is at that moment. The registry in the shadow copy can't be used: Windows writes recent changes to the hive files later, so a key made a little earlier could be missing there. Only administrators can open the copy, and it is deleted when the record is done. `hivefile.py` reads it straight from the file, because Windows refuses to load some copies.
2. **During.** It starts a kernel trace of process starts, file creates, writes, deletes and renames, and registry key and value changes. The command then starts inside a Windows job object, so every process it launches is followed, children and grandchildren included.
3. **After.** The trace stops and is read back in time order. Only events from the command's process tree are kept. Each file that tree touched is compared with the shadow copy, and each key with the copy of the registry, so files that were only read don't count. A file or folder that was renamed is known by its number on the disk, so undo brings the old name back and removes the new one. A key that is new but that the trace did not see the command make is never in the record, so undo can't delete it: it is listed under "Can't be undone". A folder created or deleted as a whole is listed with everything in it, because tools like pip build a folder elsewhere and move it into place in one step.
4. **Undo.** Shows the full list and asks for `yes`. Anything changed again since the session is marked `[!]`, with a warning, before you answer. Deleted and changed files come back from the shadow copy, and created files, folders, keys and values are removed. Registry values get their old data back. Undo only ever touches items in the record: a folder the session created that now holds other files is kept, with a note. Anything removed or overwritten is first copied to the session's `undo-backup` folder. After a fully successful undo, the shadow copy is deleted.
5. **Verify.** Runs by itself after undo. It checks each recorded change is back to its before-state, then lists files born during the session that are not in the record, without touching them. `run` notes where the drive's NTFS change journal stood when the session began, so verify reads every file created since then straight from the journal: no folder walking, and with `--everywhere` it covers the whole drive. If the journal no longer reaches back that far, it walks the usual leftover places instead (pip and uv caches, `.cache`, `%TEMP%`, the Python folders).

**Registry key names.** The kernel names most registry events only by a key object, not a path. The trace therefore also records key opens and closes, and full names are rebuilt from the object each event points at, with an owner process so the map is cleared when a process exits.

## A test run

A throwaway install script was run under `cleanroom run`. It pip-installed a small local package into a folder under `%TEMP%`, appended to one existing file, deleted another and renamed a third, made a cache folder with a file in it, started a grandchild process (`cmd /c echo ...`) that wrote a file, created a registry key with a subkey and a value under `HKCU\Software`, and in an existing key changed one value, deleted one and added one.

| | |
|---|---|
| Recorded | 19 files created, 1 changed, 2 deleted; 2 keys created, 1 value added, 1 changed, 1 deleted. Exactly what the script does, nothing extra |
| Processes followed | 3 (python, its pip child, the `cmd` grandchild) |
| Trace | 21,149 events system-wide, 9,913 from the command's processes, none lost, 13 MB (deleted after reading) |
| Shadow copy | 7.7 s |
| Reading the trace / comparing with the shadow copy | 0.2 s / 0.6 s |
| Helper's peak memory | 43 MB |
| Undo | 27 of 27 steps done, shadow copy deleted |
| Verify, leftover check | 0.0 s from the change journal (9.4 s by walking folders) |

Afterwards, checked by hand: the registry values had their old data, the new key was gone, all four test files had their original text, and the install folder, cache and grandchild's file were gone. Answering `no` at the undo question changed nothing. A separate process writing a file into `%TEMP%` during the session was not in the record (it is outside the process tree) and verify listed it as a leftover.

This run found three bugs the unit tests had missed, each now fixed and covered by a test: files inside folders that pip moves into place had no events of their own; registry events named keys by kernel object rather than path; and the shadow copy could hold a registry older than the moment it was taken.

## Limits

- It follows the command's own processes. Work handed to a Windows service is done by that service: an `.msi` install (the Windows Installer service does the real work), Windows Update, a scheduled task, a COM server. Those changes are not in the record. `cleanroom verify --everywhere` (new files anywhere on C:) and `regsearch snap` / `regsearch diff` show what it misses.
- Registry undo covers `HKCU` (including `HKCU\Software\Classes`), `HKLM\SOFTWARE` and `HKLM\SYSTEM`. Changes anywhere else are listed under "Can't be undone" and never touched.
- Files on a drive with no shadow copy are listed under "Can't be undone". C: is copied by default; add others with `--drive`.
- A key used through a handle the command didn't open itself can't be named. `show` counts them under "Left out".
- Symlinks and junctions are never followed. One the command made is removed by undo without touching what it points to; one it removed is listed under "Can't be undone", because undo does not recreate links.
- Each file is looked up in the shadow copy where it really is on disk, which is not always the path the command used. A junction or symlink above the path leads elsewhere, and a packaged app (from the Microsoft Store, or installed as MSIX) can make a folder such as `%APPDATA%\Python` show a copy it keeps under `%LOCALAPPDATA%\Packages`. As a safeguard, nothing made before the session started ever counts as created, so undo can't delete it: it is listed under "Can't be undone" instead.
- The trace covers the whole system while the command runs and keeps only the command's events afterwards, so long installs make bigger trace files.
- A shadow copy uses disk space while it exists. `undo` or `accept` deletes it, and `cleanroom list` shows sessions that still have one.
- If the cleanroom window is closed before the command finishes, recording stops there. The record holds what happened up to that moment, and `show` says it was cut short.
- The consent prompt is meant to be answered by you. If another administrator's name and password are typed into it instead, the helper runs as that account, and changes to your `HKCU` are listed under "Can't be undone".

## Why Python and not C# with TraceEvent

TraceEvent is the usual way to read ETW from C#. Python was used because:

- **Nothing to download.** `ctypes` calls the same Windows functions (`OpenTrace`, `ProcessTrace`, and TDH for event layouts) with only the standard library.
- **Speed isn't the bottleneck.** The trace is read from its file after the command ends, so nothing has to keep up live. Reading 21,149 events took 0.2 s. The slow parts are the shadow copy and disk work, which C# wouldn't change.
- **The file is read in time order,** which following a process tree needs: a process start must come before that process's file events.
- **One language for all three tools,** so cleanroom reuses regsearch's path and registry code.

C# would win if a trace had to be read live for hours, for an always-on record. That isn't what cleanroom does.
