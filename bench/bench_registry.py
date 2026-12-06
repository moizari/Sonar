"""Time regsearch against `reg query /f /s` on this machine, and check both agree.

Run:  python bench/bench_registry.py           (takes several minutes, reg query is slow)
      python bench/bench_registry.py --quick   (one term instead of three)

Both tools write their output to a temp file, not the console, so neither
pays for screen drawing. Nothing here writes to the registry. It does rebuild
regsearch's own index file (in %LOCALAPPDATA%\\Sonar) to time that too.
"""

import os
import re
import subprocess
import sys
import tempfile
import time

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
PY = sys.executable
ROOT = r"HKLM\SOFTWARE"
TERMS = ["spandrel", "esrgan", "einops"]
CHECK_TERM = "python"  # a term with real matches, to compare counts


def run(cmd):
    """Run a command with output to a temp file. Returns (seconds, output text)."""
    with tempfile.TemporaryFile(mode="w+b") as out:
        t0 = time.perf_counter()
        subprocess.run(cmd, stdout=out, stderr=subprocess.STDOUT, check=False)
        secs = time.perf_counter() - t0
        out.seek(0)
        text = out.read().decode("utf-8", "replace") if cmd[0] == PY else out.read().decode("mbcs", "replace")
    return secs, text


def reg_count(text):
    m = re.search(r"End of search: (\d+) match", text)
    return int(m.group(1)) if m else None


def regsearch(*args):
    return [PY, os.path.join(SRC, "regsearch.py"), *args]


def distinct_count(text, root):
    """Count regsearch matches the way reg query does: each matching key once,
    each matching value once (even if its name and data both match), and not
    the starting key itself."""
    seen = set()
    for line in text.splitlines():
        # The [term] tag at the end is only there when more than one term was searched for.
        m = re.match(r"(KEY|NAME|DATA)\s+(\S.*?)(?:\s+->\s+(\"(.*?)\"|\(Default\)).*?)?(?:\s+\[[^\]]*\])?$", line)
        if not m:
            continue
        kind, path = m.group(1), m.group(2)
        if kind == "KEY":
            if path.lower() != root.lower():
                seen.add(("K", path.lower()))
        else:
            seen.add(("V", path.lower(), (m.group(4) or "").lower()))
    return len(seen)


def main():
    terms = TERMS[:1] if "--quick" in sys.argv else TERMS
    rows = []

    print("Warming up (one untimed walk so both tools start with the registry in memory)...", flush=True)
    run(regsearch("--keys-only", "--root", ROOT, "warmup"))

    total = 0.0
    for t in terms:
        secs, text = run(["reg", "query", ROOT, "/f", t, "/s"])
        total += secs
        rows.append((f"reg query {ROOT} /f {t} /s", secs, reg_count(text)))
        print(f"  {rows[-1][0]}: {secs:.1f} s", flush=True)
    if len(terms) > 1:
        rows.append((f"reg query, {len(terms)} terms (one run each, summed)", total, None))

    total_k = 0.0
    for t in terms:
        secs, text = run(["reg", "query", ROOT, "/f", t, "/s", "/k"])
        total_k += secs
        rows.append((f"reg query {ROOT} /f {t} /s /k", secs, reg_count(text)))
        print(f"  {rows[-1][0]}: {secs:.1f} s", flush=True)
    if len(terms) > 1:
        rows.append((f"reg query /k, {len(terms)} terms (summed)", total_k, None))

    secs, text = run(regsearch("--root", ROOT, *terms, "--limit", "0"))
    rows.append((f"regsearch --root {ROOT} {' '.join(terms)}", secs, None))
    print(f"  {rows[-1][0]}: {secs:.1f} s", flush=True)
    secs, text = run(regsearch("--keys-only", "--root", ROOT, *terms, "--limit", "0"))
    rows.append((f"regsearch --keys-only --root {ROOT} {' '.join(terms)}", secs, None))
    print(f"  {rows[-1][0]}: {secs:.1f} s", flush=True)

    secs, text = run(regsearch("index"))
    rows.append(("regsearch index (build: HKCU + HKLM\\SOFTWARE + folder listing)", secs, None))
    print(f"  {rows[-1][0]}: {secs:.1f} s", flush=True)
    secs, text = run(regsearch("--index", "--root", ROOT, *terms, "--limit", "0"))
    rows.append((f"regsearch --index {' '.join(terms)}", secs, None))
    print(f"  {rows[-1][0]}: {secs:.1f} s", flush=True)

    # Do both tools find the same things?
    print(f"Checking counts with a term that has matches ({CHECK_TERM!r})...", flush=True)
    rsecs, rtext = run(["reg", "query", ROOT, "/f", CHECK_TERM, "/s"])
    lsecs, ltext = run(regsearch("--root", ROOT, CHECK_TERM, "--limit", "0"))
    isecs, itext = run(regsearch("--index", "--root", ROOT, CHECK_TERM, "--limit", "0"))
    rc, lc, ic = reg_count(rtext), distinct_count(ltext, ROOT), distinct_count(itext, ROOT)
    rows.append((f"reg query {ROOT} /f {CHECK_TERM} /s", rsecs, rc))
    rows.append((f"regsearch --root {ROOT} {CHECK_TERM}", lsecs, lc))
    rows.append((f"regsearch --index --root {ROOT} {CHECK_TERM}", isecs, ic))

    print()
    print("| Command | Time | Matches |")
    print("|---|---:|---:|")
    for name, secs, count in rows:
        print(f"| `{name}` | {secs:.1f} s | {'' if count is None else count} |")
    print()
    print(f"Same matches for {CHECK_TERM!r}: reg query {rc}, regsearch live {lc}, regsearch index {ic}"
          + ("  (all agree)" if rc == lc == ic else "  (DIFFERENT, see above)"))


if __name__ == "__main__":
    main()
