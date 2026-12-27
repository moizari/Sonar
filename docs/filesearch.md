# filesearch

Finds any file or folder on a drive by name, in about 0.01 s, without walking the drive.

[voidtools Everything](https://www.voidtools.com/) does the same job and more: every NTFS drive at once, a service that keeps results live all the time, sorting by size and date, and years of polish. For an everyday file finder it is the better choice. filesearch is built differently: nothing to install, no service and nothing that stays running (a task catches the index up every 5 minutes and exits), results you can script, and a change-journal reader that cleanroom reuses for its leftover check.

| What | Command |
|---|---|
| Index C: (once; asks for administrator rights) | `filesearch build` |
| Names containing any of several words | `filesearch spandrel esrgan einops` |
| Words next to each other, as one phrase | `filesearch "date sheet"` |
| Names containing all of them | `filesearch --all real esrgan` |
| `*` and `?` match the whole name, as in Explorer (`[` is a plain character) | `filesearch *.gguf` |
| Part of a path | `filesearch System32\notepad.exe` |
| Leave a word out | `filesearch readme --not node_modules` |
| Only one type, or one kind of thing | `filesearch report --ext pdf`, `filesearch epic --kind pictures` |
| Newest first (or `size`, `name`, `path`) | `filesearch report --sort date` |
| Only inside one folder | `filesearch --in C:\Tools regsearch` |
| Show every match, not just the first 500 | `filesearch --limit 0 python` |
| The Sonar window, opened on a folder | `filesearch here C:\Tools` |
| The same in the console (type, press Enter) | `filesearch here --console C:\Tools` |
| Save just the paths to a file (the summary still shows on screen) | `filesearch *.gguf > models.txt` |
| Also show how long catching up took, and peak memory | `filesearch --stats notepad.exe` |
| Index size, age, and what is switched on | `filesearch info` |
| Add the Ctrl+Alt+F shortcut and "Fast search here" to the right-click menu | `filesearch shell-install` (and `shell-uninstall`) |
| Catch up every 5 minutes (Setup turns this on) | `filesearch keep-current on` (and `off`, `status`) |
| Catch up now, and fill any gap in the index | `filesearch catch-up` |

Matching ignores case in any alphabet. Folders are shown with a trailing `\`. Paths go to stdout, one per line, and the summary (how many, how long, any warning) goes to stderr, so the paths can be piped or saved on their own.

## Which results come first

The best match first, judged by three things together:

- **How well the name fits.** The very name, then names starting with it, then names with it as a word, then as part of a word. Letters that only meet by accident, such as `epic` in `CapturePicker`, come last. Of two names that fit alike, the shorter one wins.
- **What it is.** Pictures, PDFs, programs, other documents, video and audio come in that order, before every other kind of file. Folders sit among them.
- **Where it is.** Your own folders and installed programs come before the insides of Windows and other programs. Caches, `WinSxS`, `node_modules`, the Recycle Bin and temp folders go to the end.

A phrase also matches names that use `_`, `-`, `.` or nothing in place of the space, so `"date sheet"` finds `Date_Sheet.xlsx` and `DateSheet.pdf`. `--sort path` gives the plain A to Z list. `--sort date` and `--sort size` look up the 20,000 best matches on the disk, and the summary says so when there were more.

Matches in folders the index no longer has are left out and the summary says how many. When the index has a blind spot (see [Staying current](#staying-current)), each result is also checked on the disk before it is shown. With a limit, only the 50,000 best names of a very broad search are ranked in full, and its count can include a few such leftovers. `--limit 0` ranks every one.

## How it works

- **Build.** An elevated helper reads the drive's file table with `FSCTL_QUERY_FILE_LAYOUT` and writes every name to an SQLite file in `%LOCALAPPDATA%\Sonar`. This is the only step that needs administrator rights. It includes folders a normal user can't open, such as `WindowsApps`.
- **Every name, including hard links.** Windows' own files in `WinSxS` are also linked into `System32` and `Program Files`, and uv links packages from its cache into each environment. The usual enumeration call (`FSCTL_ENUM_USN_DATA`) returns one name per file, so it can't find `C:\Windows\System32\notepad.exe`. The file-layout call returns all of them and is just as fast. Old 8.3 short names are left out.
- **Full-text index.** Next to the names sits SQLite's FTS5 trigram index: every 3-letter piece of every name. A search for `notepad` asks for names holding `not`, `ote`, `tep`, `epa` and `pad`, which reads a few pages instead of 1.5 million names. Each candidate is then checked exactly in Python, because the pieces could appear in another order, so the index changes the speed and never the results. The tests run 16 kinds of search through the index and through a full scan and require the same answer.
- **Short terms still scan.** A term under 3 letters, or a wildcard pattern with no 3 plain letters in a row (`*.?`), has nothing to look up, so it reads and ranks every name (about 7 s for a single letter), and the output says so. With `--all`, one long term is enough to use the index.
- **Paths.** Full paths are rebuilt by following each match's parent folder links, with a cache. They are read hundreds at a time.

## Staying current

NTFS keeps a change journal: a log of every file created, deleted or renamed. Each search first replays the journal from where the last one stopped. In normal use that takes 0.00 to 0.4 s, and 0.16 s after 1,000 new files. Reading the journal needs no administrator rights, but Windows leaves file names out of what it gives a normal user, so each changed file is opened by its ID to learn its current name and every name it has. A folder rename is a single change, and everything inside moves with it.

The catch: the journal is a fixed-size ring. On a busy 32 MB system-drive journal it has been seen to reach back only 8 minutes. If more changes than that happen between two catch-ups, the journal no longer reaches the index's last update and the changes in between are lost. filesearch then carries on from the oldest change the journal still holds, so everything after that is applied, and every search names the window that may be wrong, for example `Changes made between 5 Dec 20:10 and 6 Dec 06:44 may be missing.` Two things keep that rare and short.

**A catch-up every 5 minutes.** `filesearch keep-current on` adds a per-user scheduled task (no administrator rights) that runs `filesearch catch-up` every 5 minutes while you are signed in. It replays the journal and exits, usually in under a second and under 60 MB, with nothing left running in between. Setup turns it on, and `filesearch keep-current off` turns it off. It covers C:. Windows does not start it while a laptop is on battery. A process that watches the journal all the time was left out on purpose: it costs memory all day, and changes made while it isn't running can still be lost.

**A gap is filled without administrator rights.** When a catch-up finds a gap, it fills it before it exits. Windows stamps every folder with the time a name in it was last made, renamed or deleted, and nothing resets that stamp, not even a program that sets a folder's modified date back. So the repair asks every folder in the index for its stamp, lists the ones changed since the gap began, compares them with the index, and looks up each name that differs. A folder made in the gap is read with everything inside it. The window does the same for the drive it shows when it opens on an index with a gap (after the PC was off or busy, say), in a separate program, so you can search meanwhile. If a repair is cut short, the gap stays named and the next one starts again.

The Windows image that Windows Sandbox and containers use (`C:\ProgramData\Microsoft\Windows\Containers\Layers`) is left out. Windows' own driver for it, `wcifs.sys`, never lets go of a folder opened in there, by any program and by path or by ID, and each one costs about 4 KB of memory until the PC restarts. It held 161,619 of 567,755 folders on the PC below, so one repair that opened them all would have cost about 600 MB. A layer that is added or deleted is still noticed, and what is in the index already can still be found.

Folders you can't open yourself are left to a build. On the PC below that was 19,978 of 566,000, nearly all of them Windows' own (`System32\config`, for example). `filesearch info` says how many, and `filesearch build` reads those too.

## The window

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="window-dark.png">
  <img src="window.png" alt="The Sonar window's Files tab searching C:\Program Files\Docker for docker desktop">
</picture>

The window has three tabs along the top: **Files**, **Registry** and **Clean room**. The other two are regsearch and cleanroom in the window, described in [regsearch.md](regsearch.md#in-the-window) and [cleanroom.md](cleanroom.md#in-the-window). This section is about Files.

Results change as you type. Under the search box, **All of C:** and **Only C:\Windows** (or whichever folder it was opened on) switch between the whole drive and that folder. Beside them are three choices:

- **As one phrase**: what you type is one piece, spaces included. Or **Every word**, in any order, or **Any word**.
- **Everything**, or only folders, programs, documents, pictures, video or audio.
- **Best match first**, or by name, by folder, newest or largest first.

The box also takes `"exact words"` in quotes, `-word` to leave a word out, `ext:pdf,docx`, and a path or part of one. Each row shows the size and when the file last changed, and more results load as you scroll. When nothing on the drive holds what you typed, the window shows the closest names instead (`notepda` finds Notepad) and says so. When the name is there but not as the kind you picked, it says that and offers to look at everything. The commands never guess. Coming back to the window after a few seconds searches again, so files made or deleted meanwhile are right.

 The line at the bottom says when the index last caught up.

Each of these opens a menu drawn in the window's own colours. One menu is open at a time: pressing another button goes straight to its menu, and Esc, a click elsewhere or typing closes it. Right-click menus on all three tabs work the same way.

**All of C:** (or Alt+Down) lists the PC's fixed drives, each with its file system and how fresh its index is, and picking one searches it. A drive with no index yet offers to build one, which takes one Windows prompt and about 30 s. A drive Sonar can't search says why: one that isn't NTFS (FAT32 or exFAT) has no file table to read, and one locked with BitLocker has to be unlocked first.

When a search inside a folder finds nothing, the window offers to search the whole drive in one click. When the index has a blind spot (see [Staying current](#staying-current)), a banner above the results names the time it covers while Sonar fills it, usually in under a minute. Search works meanwhile, and the results refresh when it is done. If it can't be filled, the banner has a **Rebuild index** button, which rebuilds the index in about 30 s once you approve the Windows prompt. While it runs, the button becomes a bar that fills as the file table is read, with the count of files and folders under it, and says Done when the index is whole again. If a build fails, the window says why, in place of the results. On the very first run, with no index yet, the window offers to build one and waits for you to say so.

**The colours** are yours to pick: the button at the top right (or Ctrl+comma) opens them, and each one shows at once.

![The colours menu open over a search, in the light and the dark window](colours.png)

- **System** follows the Windows light or dark setting. **Light** and **Dark** stay with one of them. The menu offers the sets for the one picked: with **System**, those for what Windows is set to now.
- For light there are Buoy, Lighthouse, Lagoon, Sandbar, Seagrass, Harbour and Sea urchin. Lagoon is used until you pick another.
- For dark there are Lighthouse, Trench, Red watch, Kelp, Abyss, Driftwood and Squid ink. Squid ink is used until you pick another.

Light and dark each keep the set picked for them, so with **System** on the window changes to the other one when Windows does. The choice covers all three tabs and is kept in `%LOCALAPPDATA%\Sonar\window.json`.

While the window gets ready, a small buoy bobs on the water with its light blinking, in either theme. While an index is built, a radar turns and lights up what it passes. A search that finds nothing shows a radar sweep or two rolling waves. They all stand still when the Windows setting **Animation effects** (Settings, Accessibility, Visual effects) is off.

The window brings its own fonts in `src\fonts`: Space Grotesk and JetBrains Mono when it is dark, Bricolage Grotesque and Inter Tight when it is light. All four are under the SIL Open Font License, and each one's license text sits next to it. They are loaded for this window only (`AddFontResourceEx` with its private flag), so nothing is installed and no other program sees them. If one is missing, the window uses a font that comes with Windows instead: Bahnschrift, Segoe UI, Cascadia Mono or Consolas.

Press **Ctrl+Alt+F** anywhere to open it for the whole system drive (usually C:), or right-click a folder and choose "Fast search here" to start inside that folder. Pressing the shortcut again while the window is open brings that window to the front instead of opening a second one.

| Key | What it does |
|---|---|
| Up, Down, Page Up, Page Down | move through results without leaving the search box |
| Ctrl+Home, Ctrl+End | the first result, or the last one loaded (going there loads more) |
| Enter, or double-click | show the result in Explorer (pressed right after typing, it waits for the new results) |
| Ctrl+Enter | open it |
| Ctrl+Shift+C | copy its full path |
| Esc | clear the box, or close the window when it is already empty |
| Alt+Down | list the PC's drives |
| Ctrl+comma | pick the window's colours |
| Ctrl+1, Ctrl+2, Ctrl+3 | switch to Files, Registry or Clean room |
| Ctrl+Tab, Ctrl+Shift+Tab | the next or the previous tab |
| Right-click a result | the same choices in a menu |

The search runs on its own thread with its own SQLite connection, so the box never waits for it. It starts 60 ms after the last key. If a new key arrives while a search is still running (only possible with 1 or 2 letters), that search is interrupted and only the newest counts. Results cross back to Tk's thread through a queue that the window polls, because Tk may only be touched from its own thread. Before a search the window replays the change journal, at most every 2 s, so a file saved a moment ago shows up. It uses about 43 MB when it opens and 58 to 67 MB once a few searches have loaded their icons (working set, measured on C:), and nothing once closed.

Each result shows the icon Explorer would show for it. `shellicon.py` asks the shell for it through `IShellItemImageFactory`, the same call Explorer uses, and turns the bitmap into a PNG that Tk can show. That runs on a thread of its own, so a row first shows a plain file or folder glyph and the real icon replaces it a moment later. Files of one type share one icon, so a search with 500 text files asks the shell once. Programs, shortcuts, `.ico` files and folders carry their own icons, so each of those is asked for separately.

The shortcut is a Start menu entry, `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Sonar.lnk`, with Ctrl+Alt+F set as its hotkey. Explorer watches Start menu hotkeys itself, so nothing of Sonar's runs in the background waiting for the key. Before the window starts, it looks for an open Sonar window with the same title, and if there is one it restores it and brings it forward. To use another key, open the shortcut's Properties in that folder and set one; `shell-uninstall` removes the shortcut (only a `Sonar.lnk` that points at filesearch).

The right-click entry is written under `HKCU\Software\Classes` (`Directory\shell`, `Directory\Background\shell` and `Drive\shell`), one `Sonar.FastSearchHere` key in each, and runs through `pythonw.exe` so no console window appears. Its icon is `src\sonar.ico` from the cloned folder, which the window also uses for its title bar, its taskbar button and the logo beside the search box, so the folder should stay where it was when `shell-install` ran (run it again after moving it). Install refuses to overwrite a key of that name that runs something else, and notes any parent key it had to create so uninstall removes exactly what install added.

Run `shell-install` from a normal PowerShell or Command Prompt. A terminal inside a packaged (MSIX) app runs with that app's package identity, and Windows redirects its `HKCU` writes into the app's private registry. The command reports success and can read its own write back, but Explorer never sees it.

## Measurements

C: held 1,498,102 files and folders, plus 82,867 extra names of hard-linked files.

| | |
|---|---|
| Build: read the file table and write the names | 16.4 s, helper peak 56 MB |
| Add the full-text index | about 7 s, 35 MB |
| Index on disk | 182 MB: 86 MB of names, 96 MB of full-text index |
| Memory when not searching | 0 MB |
| Fill a gap of a day, on 566,000 folders (18,129 of them changed) | 36 s |
| Fill a gap of 6 days (72,308 changed) | 45 s, 174 MB |

`python bench/bench_files.py`: each search runs as its own process three times; the middle time and the highest peak memory are shown. Figures in brackets are from before the full-text index. The first five were measured again once results were ranked, with the PC in use. Scoring every match is what makes `python` and `e` slower than an unranked list would be.

| Search | Whole command | Search itself | Peak memory | Matches |
|---|---:|---:|---:|---:|
| `filesearch spandrel esrgan einops` | 0.37 s (0.56) | 0.01 s (0.43) | 32 MB | 3 |
| `filesearch notepad.exe` | 0.21 s (0.33) | 0.01 s (0.20) | 32 MB | 11 |
| `filesearch *.gguf` | 0.21 s (0.32) | 0.00 s (0.20) | 32 MB | 0 |
| `filesearch python` | 0.60 s (0.61) | 0.37 s (0.45) | 71 MB | 37,851 |
| `filesearch e` (one letter, still a full scan) | 7.21 s (1.13) | 6.93 s (0.99) | 90 MB | 1,541,019 |
| For comparison: `dir C:\*notepad.exe* /s /b /a` | 98.8 s | | | 17 |

`dir` found one fewer because it can't open `WindowsApps`. "Whole command" includes starting Python, about 0.13 s, which is now most of it.

Checked against the disk: every name under a user profile's Downloads folder (118,460), `Program Files` (171,723) and `System32` (41,886) matched a walk of the same folders exactly. Creating, renaming, moving and deleting test files showed up correctly in the very next search.

**Choosing the full-text index settings.** Two kinds were measured on a copy of the real index. The default (`detail=full`) added 161 MB and took 11.6 s. `detail=none`, which records only which names hold a piece and not where, added 86 MB, took 8.3 s, and searched just as fast, so it is the one used. Two simpler-looking queries were measured and dropped: SQLite's `LIKE` through the index ignores case only for English letters, and `LIKE ... ESCAPE` (needed to treat `%` and `_` literally) skips the index and takes 0.3 s. Index files made before the full-text index existed are upgraded by their first search. Never run `VACUUM` on the index file: it can renumber the rows the full-text index points at.

## Limits

- NTFS only, one index per drive (`--drive D:` for `build` and `info`).
- Names only, not file contents.
- New names inside folders you can't open yourself (`WindowsApps`, `System Volume Information`) are picked up only by the next build. Deletions there are still applied.
- If the index falls further behind than the journal reaches, searches name the hours that may be wrong until the gap is filled, which takes about half a minute.
- Filling a gap leaves out folders you can't open yourself, and what changed inside the Windows image that Windows Sandbox and containers use, until the next build.
