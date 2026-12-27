# regsearch

Fast registry search, plus snapshots and a diff that show what an install or uninstall really changed.

regsearch never writes to the registry. Every key is opened with query and enumerate rights only, and the only registry calls in the code are `OpenKeyEx`, `QueryInfoKey`, `EnumKey`, `EnumValue` and `CloseKey`. The test `test_only_read_calls_are_used` fails if any other call is added. The only files it writes are its own snapshots.

## Search

| What | Command |
|---|---|
| Key names, value names and value data, for any of several terms, in one pass | `regsearch spandrel esrgan einops` |
| Words next to each other, as one phrase | `regsearch "visual studio"` |
| Leave a word out | `regsearch notepad --not muicache` |
| Key names only (fastest) | `regsearch --keys-only spandrel` |
| Key and value names, not data | `regsearch --names spandrel` |
| Only part of the registry (repeat for more) | `regsearch --root HKCU\Software\Python python` |
| Also look inside binary data (paths in MRU lists and so on) | `regsearch --binary esrgan` |
| Search the saved index instead (instant, but only as fresh as the index) | `regsearch --index spandrel` |
| Show every match, not just the first 500 | `regsearch --limit 0 python` |
| In order of path instead of best match first | `regsearch --sort path python` |

Matching ignores case and finds the term anywhere in a name or value. The default scope is `HKCU` and `HKLM\SOFTWARE` (which includes `WOW6432Node`). Keys you have no permission to read are skipped and counted, never an error. A `--root` key that doesn't exist is named and left out. The exit code is 0 when something matched and 1 when nothing did, like `findstr`.

Keys with the best match come first, whichever hive they are in: a key of that very name, then names starting with it, then parts of names, then data. Letters that only meet by accident (`epic` in `CapturePicker`) and lists Windows keeps for itself (`MuiCache`, `Installer\UserData` and the like) go to the end. Matches in one key stay together, the key itself first. A value whose name and data both match is listed once, and so is a key reached two ways: your account under `HKU` is `HKCU`, and `ControlSet001` is `CurrentControlSet`.

A phrase also matches `_`, `-`, `.` or nothing in place of its space, so `"visual studio"` finds `VisualStudio`.

Matches go to stdout, one per line, and progress and the summary go to stderr, so `regsearch python > hits.txt` saves only the matches. When you search for more than one term, each line ends with the terms it matched, such as `[spandrel, esrgan]`.

A plain search always scans the live registry, so results are the registry as it is right now. `regsearch index` saves a snapshot named `index`; `--index` then searches that file in under a second and says how old it is. `--binary` always scans live, because the index stores only text values.

## Snapshots and diff

```powershell
regsearch snap before
# install, use and uninstall something
regsearch diff before
```

`diff before` takes a fresh snapshot (saved as `before-now`) and compares. To compare two saved snapshots: `regsearch diff before after`.

A snapshot holds every registry key with its last-write time, every value (name, type, a hash of its data, and the text of string values), and a listing of `%LOCALAPPDATA%` (which holds `%TEMP%`), `%APPDATA%`, `%USERPROFILE%\.cache`, `%ProgramData%` and both Program Files folders. Add folders with `--folder D:\Tools`, or leave them out with `--no-files`. What is inside `%ProgramData%\Microsoft\Windows\Containers\Layers`, the Windows image that Windows Sandbox and containers use, is not listed: Windows keeps about 4 KB of memory for every folder opened in there until the PC restarts.

The diff lists keys, values and files that were added, removed or changed, grouped by where they are. A new key or folder with things inside is one line with a count, so a 300-file package is one line, not 300. This catches what a name search misses: a value that points into the app's folder without containing its name, a cache folder under another name, a changed setting.

A PC changes things all the time (browsers, Windows caches), so a diff always has some noise:

| What | Command |
|---|---|
| Only lines mentioning a term | `regsearch diff before --grep esrgan` |
| Hide known noise | `regsearch diff before --ignore MrtCache` |
| Show every line | `regsearch diff before --limit 0` |
| What a snapshot covers | `regsearch info before` |

Snapshots live in `%LOCALAPPDATA%\Sonar`. A full one is about 145 MB, so delete old ones when done.

## In the window

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="registry-dark.png">
  <img src="registry.png" alt="The Sonar window's Registry tab searching for docker desktop">
</picture>

The Sonar window's **Registry** tab does the same two jobs. **Search** takes what you type as one phrase, then Enter, and lists every key that matches with its values under it, best match first, with the words marked. A key with many matching values shows the first few, and a row under them opens the rest. **As one phrase** can be changed to every word or any word (with any word, the line at the bottom counts each one), quotes make it exact, and `-word` leaves a word out. The choices under the box pick names and data, names only or key names only, and which part of the registry to read: HKCU and HKLM\SOFTWARE as the command does, or HKCU, HKLM, or those two and HKU. **Use the index** searches the saved index instead, like `--index`. Changing a choice searches again. **Stop**, or Esc, ends a scan under way. Enter or a double-click on a result opens Registry Editor at that key, and Ctrl+Shift+C copies its path.

Registry Editor opens at the key it showed last, so the tab first sets that key (the `LastKey` value under `HKCU\Software\Microsoft\Windows\CurrentVersion\Applets\Regedit`) and then starts it. That is the only registry write in the tab. Searching and snapshots never write.

**Snapshots** lists the saved snapshots, newest first. Name one and press **Take snapshot**, or pick one and press **Compare with now**, which takes a new snapshot (kept as `NAME-now`, as `diff NAME` does) and compares the two. **Compare with…** compares two saved ones. The result shows the registry and file changes under their own headings, and **Only lines with** keeps the lines that hold some words, like `--grep`. Esc goes back to the list.

## Speed

Measured with `python bench/bench_registry.py` on a 6-core, 12-thread Windows 11 desktop. `HKLM\SOFTWARE` held 519,662 keys and 806,201 values. Both tools wrote to a file, not the screen.

| Search over HKLM\SOFTWARE | Time |
|---|---:|
| `reg query HKLM\SOFTWARE /f spandrel /s` (one term) | 61.4 s |
| `reg query` for three terms (one run each) | 183.5 s |
| `regsearch --root HKLM\SOFTWARE spandrel esrgan einops` | 4.2 s |
| `reg query ... /s /k` (key names only), three terms | 17.8 s |
| `regsearch --keys-only`, three terms | 2.8 s |
| `regsearch index` (HKCU, HKLM\SOFTWARE and 807,000 files and folders) | 13.7 s |
| `regsearch --index spandrel esrgan einops` | 0.7 s |

Both tools find the same things: for `python`, `reg query` found 4,011 matches in 58.7 s, the live scan the same 4,011 in 4.1 s, and the index the same 4,011 in 0.4 s. A diff of two full snapshots takes about 1.5 s.

## Design notes

**Why it is faster than `reg query`.** `reg query /f` walks the hive key by key, checks one term per run, turns data of every type into text, and formats everything for the console. regsearch checks all terms in one walk, reads data only from text values (the only place a name or path can be, unless `--binary` is given), and splits the walk across worker processes.

**Processes, not threads.** One thread walked `HKLM\SOFTWARE` in 11.7 s and 12 threads took 18 s. Each registry call is tiny, so threads spend their time contending for Python's GIL. Separate processes don't share it. On a 6-core CPU, 6 processes were fastest, and that is the default (`--jobs N` to change it).

**Work stealing.** A busy worker hands an unvisited subtree to an idle one, always the shallowest it has, so no worker sits waiting while another finishes `HKLM\SOFTWARE\Classes`. Hand-offs happen only when a worker is actually waiting, because each one costs a pickle and a wake-up.

**Snapshots.** Rows go into staging tables with no keys, so inserts in any order are cheap, then move to the real tables sorted by key, which packs the pages tightly. Keys and files are identified by a blake2b hash of their path, so a diff is a join on one integer column.

**Why Python and not C#.** C# would make each registry call a little cheaper, but the time goes into about 3 million calls into Windows, and Windows has no faster bulk API for reading the registry. With processes, Python already beats `reg query` by 15 to 44 times and needs nothing installed.

**No live watcher.** The usual way to watch the registry (`RegNotifyChangeKeyValue`) says that something changed under a key, not what. A watcher would have to re-read and compare, which is a slower snapshot on a timer. Recording exactly what changed needs kernel event tracing, which is what cleanroom does, and only while its command runs.
