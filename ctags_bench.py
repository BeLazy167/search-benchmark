#!/usr/bin/env python3
"""Universal Ctags symbol lookup: build one tags file, then a fresh readtags process per symbol.

Scores "expected file found" for symbols.json, the metric codebase_bench.py uses, and also
records whether a returned tag sits on the expected line. Tag build time is separate from
query time. Tags find definitions only; they cannot answer caller questions.
"""

import argparse
import hashlib
import json
from pathlib import Path
import random
import statistics
import subprocess
import time

BASE = Path(__file__).resolve().parent
ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}


def lookup(readtags, tags, name):
    proc = subprocess.run([readtags, "-t", str(tags), "-", name], env=ENV, capture_output=True)
    if proc.returncode or proc.stderr:
        raise RuntimeError(f"readtags exited {proc.returncode}")
    found = set()
    for line in proc.stdout.decode().splitlines():
        tag, path, address = line.split("\t")[:3]
        if tag == name:
            found.add((path, int(address.removesuffix(';"'))))
    return found, len(proc.stdout)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repeats", type=int, default=7)
    p.add_argument("--output", type=Path)
    p.add_argument("--map-tsx", action="store_true",
                   help="also parse .tsx files as TypeScript (ctags 6.2.1 maps only *.ts by default)")
    a = p.parse_args()
    if a.repeats < 1:
        p.error("--repeats must be positive")
    a.output = a.output or BASE / ("ctags-results-map-tsx.json" if a.map_tsx else "ctags-results.json")
    extra = ["--map-TypeScript=+.tsx"] if a.map_tsx else []
    bin_dir = BASE / "tools/ctags/bin"
    ctags, readtags = str(bin_dir / "ctags"), str(bin_dir / "readtags")
    corpus = BASE / "corpus"
    manifest = json.loads((BASE / "manifest.json").read_text())
    work = BASE / "work/ctags"
    work.mkdir(parents=True, exist_ok=True)
    file_list, tags = work / "files.txt", work / "TAGS"
    file_list.write_text("".join(f["path"] + "\n" for f in manifest["files"]))
    tags.unlink(missing_ok=True)
    start = time.perf_counter()
    build = subprocess.run(
        [ctags, "--options=NONE", *extra, "--sort=yes", "--excmd=number", "-f", str(tags), "-L", str(file_list)],
        cwd=corpus, env=ENV, capture_output=True, text=True,
    )
    build_seconds = time.perf_counter() - start
    if build.returncode:
        raise SystemExit(f"ctags exited {build.returncode}")
    tagged_files = {
        line.split("\t")[1] for line in tags.read_text(errors="replace").splitlines() if not line.startswith("!_")
    }
    symbols = [{"id": f"symbol-{i:02d}", **s} for i, s in enumerate(json.loads((BASE / "symbols.json").read_text()))]
    results = {
        "tool": "universal-ctags",
        "version": subprocess.run([ctags, "--version"], env=ENV, capture_output=True, text=True).stdout.splitlines()[0],
        "ctags_sha256": hashlib.sha256(Path(ctags).read_bytes()).hexdigest(),
        "readtags_sha256": hashlib.sha256(Path(readtags).read_bytes()).hexdigest(),
        "build": {
            "seconds": build_seconds,
            "tags_bytes": tags.stat().st_size,
            "files_listed": len(manifest["files"]),
            "files_with_tags": len(tagged_files),
            "stderr_lines": len([l for l in build.stderr.splitlines() if "No options will be read" not in l]),
        },
        "extra_options": extra,
        "timing_boundary": "fresh readtags process + capture + parse per symbol; tag build timed separately",
        "trials": [],
    }
    rng = random.Random(617)
    for trial in range(-1, a.repeats):
        rng.shuffle(symbols)
        for s in symbols:
            start = time.perf_counter_ns()
            found, output_bytes = lookup(readtags, tags, s["query"])
            ms = (time.perf_counter_ns() - start) / 1e6
            results["trials"].append({
                "id": s["id"],
                "kind": "symbol",
                "trial": trial,
                "milliseconds": ms,
                "expected_file_found": any(path == s["path"] for path, _ in found),
                "expected_line_found": (s["path"], s["line"]) in found,
                "match_count": len(found),
                "output_bytes": output_bytes,
            })
    a.output.write_text(json.dumps(results, indent=2) + "\n")
    rows = [r for r in results["trials"] if r["trial"] >= 0]
    print(
        "universal-ctags build_seconds", round(build_seconds, 3),
        "files_with_tags", len(tagged_files), "/", len(manifest["files"]),
        "file_found", sum(all(r["expected_file_found"] for r in rows if r["id"] == s["id"]) for s in symbols), "/", len(symbols),
        "line_found", sum(all(r["expected_line_found"] for r in rows if r["id"] == s["id"]) for s in symbols), "/", len(symbols),
        "median_ms", round(statistics.median(r["milliseconds"] for r in rows), 3),
    )


if __name__ == "__main__":
    main()
