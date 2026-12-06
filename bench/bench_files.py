"""Timing for filesearch on this machine:  python bench/bench_files.py

Needs an index already built (filesearch build). Each search runs as its own
process, the way you would run it, three times; the middle time is reported
with the peak memory that `--stats` prints. Then 1,000 files are made and deleted
to time catching up from the change journal, and `dir /s /b` (Windows' own
way to find a name on the whole drive) is timed once for comparison.
"""

import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
FS = [sys.executable, os.path.join(SRC, "filesearch.py")]


def run(args):
    """One search as its own process, with --stats, read back from the summary on stderr."""
    t = time.perf_counter()
    err = subprocess.run(FS + args + ["--stats"], capture_output=True, text=True, encoding="utf-8",
                         errors="replace").stderr
    wall = time.perf_counter() - t
    found = re.search(r"([\d,]+) match(?:es)? in ([\d.]+) s\.", err)
    caught = re.search(r"caught up first: ([\d,]+) changes? in ([\d.]+) s\. Peak memory ([\d.]+) MB", err)
    if not (found and caught):
        raise SystemExit(f"Could not read filesearch's summary for {' '.join(args)}:\n{err}")
    return {"wall": wall, "matches": found.group(1), "seconds": float(found.group(2)),
            "changes": caught.group(1), "catch_up": float(caught.group(2)), "peak": float(caught.group(3))}


def main():
    queries = [["spandrel", "esrgan", "einops"], ["notepad.exe"], ["*.gguf"], ["python"], ["e"],
               ["regsearch", "--in", os.path.expanduser(r"~\Downloads")]]
    rows = []
    run(["warmup"])
    for q in queries:
        res = [run(q + ["--limit", "20"]) for _ in range(3)]
        rows.append((" ".join(q), statistics.median(r["wall"] for r in res),
                     statistics.median(r["seconds"] for r in res), max(r["peak"] for r in res), res[-1]["matches"]))
    print("| Search | Whole command | Search itself | Peak memory | Matches |")
    print("|---|---:|---:|---:|---:|")
    for q, wall, inner, mb, n in rows:
        print(f"| `filesearch {q}` | {wall:.2f} s | {inner:.2f} s | {mb:.0f} MB | {n} |")

    d = tempfile.mkdtemp(prefix="fs-bench-")
    for i in range(1000):
        with open(os.path.join(d, f"bench-{i}.txt"), "w") as f:
            f.write("x")
    r = run(["fs-bench-zz"])
    print(f"\nAfter creating 1,000 files: the next search applied {r['changes']} changes in {r['catch_up']:.2f} s "
          f"(whole command {r['wall']:.2f} s, peak {r['peak']:.0f} MB).")
    shutil.rmtree(d)
    r = run(["fs-bench-zz"])
    print(f"After deleting them: {r['changes']} changes in {r['catch_up']:.2f} s (whole command {r['wall']:.2f} s).")

    t = time.perf_counter()
    r = subprocess.run('dir C:\\*notepad.exe* /s /b /a', shell=True, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    n = len([x for x in r.stdout.splitlines() if x.strip()])
    print(f"\n`dir C:\\*notepad.exe* /s /b /a`: {time.perf_counter() - t:.1f} s, {n} matches")


if __name__ == "__main__":
    main()
