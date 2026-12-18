#!/usr/bin/env python3
"""All literal queries in one process per tool, scored per query by the text_bench oracle.

Each output line is attributed to every literal it contains, overlaps included, so each
query's (path, line) set can be checked on its own. The timed region covers the process
(or SDK call and pagination), output capture, parsing and attribution.
"""

import argparse
import json
import os
from pathlib import Path
import random
import shutil
import statistics
import subprocess
import sys
import time

from text_bench import BASE, C_ENV, verify_corpus


def attribute(lines, literals):
    """lines: iterable of (path, line, content); literals: {query_id: literal}."""
    found = {qid: set() for qid in literals}
    for path, number, content in lines:
        for qid, literal in literals.items():
            if literal in content:
                found[qid].add((path, number))
    return found


def cli_batch(argv, corpus, literals):
    proc = subprocess.run(argv, cwd=corpus, env=C_ENV, capture_output=True)
    if proc.returncode not in (0, 1):
        raise RuntimeError(f"{argv[0]} exited {proc.returncode}")
    lines = []
    for line in proc.stdout.split(b"\n"):
        if line:
            path, number, content = line.split(b":", 2)
            lines.append((path.decode().removeprefix("./"), int(number), content))
    encoded = {qid: literal.encode() for qid, literal in literals.items()}
    return attribute(lines, encoded), len(proc.stdout), 1


def fff_batch(finder, corpus, literals, stats):
    """fff cuts line_content to 512 bytes and then reports no match_ranges. Such a line was
    matched, but its text cannot say by which literal, so reread that line from the file."""
    lines, cursor, pages, output_bytes, files = [], None, 0, 0, {}
    stats["lines_reread"] = 0
    while True:
        r = finder.multi_grep(
            list(literals.values()),
            mode="plain",
            smart_case=False,
            max_file_size=1048576,
            max_matches_per_file=1000000,
            page_limit=10000,
            time_budget_ms=0,
            cursor=cursor,
        )
        if r.regex_fallback_error:
            raise RuntimeError(r.regex_fallback_error)
        for m in r.items:
            path, content = m.relative_path.removeprefix("./"), m.line_content
            if not m.match_ranges:
                if path not in files:
                    files[path] = (corpus / path).read_bytes().split(b"\n")
                content = files[path][m.line_number - 1].decode()
                stats["lines_reread"] += 1
            lines.append((path, m.line_number, content))
            output_bytes += len(f"{m.relative_path}:{m.line_number}:{m.line_content}\n".encode())
        pages += 1
        if not r.has_more:
            return attribute(lines, literals), output_bytes, pages
        if r.next_cursor() is None or pages > 10000:
            raise RuntimeError("fff pagination made no progress")
        cursor = r.next_cursor()


def single_query_medians(path, tool):
    if not path.exists():
        return None
    rows = [r for r in json.loads(path.read_text())["trials"] if r["tool"] == tool and r["trial"] >= 0]
    by_query = {}
    for r in rows:
        by_query.setdefault(r["query_id"], []).append(r["milliseconds"])
    return sum(statistics.median(v) for v in by_query.values()) if by_query else None


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repeats", type=int, default=7)
    p.add_argument("--smoke", action="store_true")
    p.add_argument("--tools", default="ripgrep,grep,ugrep,gnu-grep,fff-sdk")
    p.add_argument("--single", type=Path, default=BASE / "text-results.json",
                   help="single-query results to report beside the batch time")
    p.add_argument("--output", type=Path, default=BASE / "batch-results.json")
    a = p.parse_args()
    if a.repeats < 1:
        p.error("--repeats must be positive")
    corpus = (BASE / "corpus").resolve()
    manifest = json.loads((BASE / "manifest.json").read_text())
    verify_corpus(corpus, manifest)
    queries = json.loads((BASE / "queries.json").read_text())
    if a.smoke:
        queries = queries[:2]
    literals = {q["id"]: q["query"] for q in queries}
    if any("\n" in literal for literal in literals.values()):
        raise SystemExit("a literal contains a newline and cannot go in a pattern file")
    work = BASE / "work"
    work.mkdir(exist_ok=True)
    patterns = work / "batch-patterns.txt"
    patterns.write_text("".join(literal + "\n" for literal in literals.values()))
    rg = shutil.which("rg") or json.loads((BASE / "tools.json").read_text())["ripgrep"]["path"]
    commands = {
        "ripgrep": [rg, "--no-config", "--hidden", "--no-ignore", "-F", "-n", "--no-heading", "--color", "never",
                    "-f", str(patterns), "."],
        "grep": ["/usr/bin/grep", "-r", "-F", "-n", "-H", "-f", str(patterns), "."],
        "ugrep": [str(BASE / "tools/ugrep/bin/ugrep"), "--no-config", "--color=never", "-r", "-F", "-n", "-H",
                  "-f", str(patterns), "."],
        "gnu-grep": [str(BASE / "tools/grep/bin/grep"), "--color=never", "-r", "-F", "-n", "-H",
                     "-f", str(patterns), "."],
    }
    tools = a.tools.split(",")
    unknown = set(tools) - set(commands) - {"fff-sdk"}
    if unknown:
        p.error(f"unknown tools {sorted(unknown)}")
    runners, setup, stats = {}, {}, {tool: {} for tool in tools}
    finder = None
    for tool in tools:
        if tool == "fff-sdk":
            sys.path.insert(0, str(BASE / "fff/sdk"))
            import fff

            cache = BASE / "fff/cache-batch"
            cache.mkdir(exist_ok=True)
            start = time.perf_counter()
            finder = fff.FileFinder(str(corpus), watch=False, frecency_db_path=str(cache / "frecency"),
                                    history_db_path=str(cache / "history"))
            if not finder.wait_for_scan_blocking(60000):
                raise RuntimeError("fff initial scan timed out")
            scan = time.perf_counter() - start
            while not finder.scan_progress.is_warmup_complete and time.perf_counter() - start < 120:
                time.sleep(0.005)
            setup[tool] = {"scan_seconds": scan, "warmup_seconds": time.perf_counter() - start,
                           "fff_version": fff.__version__, "call": "FileFinder.multi_grep"}
            runners[tool] = lambda: fff_batch(finder, corpus, literals, stats[tool])
        else:
            runners[tool] = lambda argv=commands[tool]: cli_batch(argv, corpus, literals)
    expected = {q["id"]: {(x["path"], x["line"]) for x in q["expected"]} for q in queries}
    results = {
        "corpus_sha256": manifest["corpus_sha256"],
        "cpu_count": os.cpu_count(),
        "load_average_at_start": os.getloadavg(),
        "query_count": len(queries),
        "commands": {t: commands.get(t, "fff.FileFinder.multi_grep") for t in tools},
        "setup": setup,
        "timing_boundary": "one process (or SDK multi_grep with pagination) for all literals + capture + parse + per-literal attribution",
        "trials": [],
    }
    order = list(tools)
    rng = random.Random(617)
    try:
        for trial in range(-1, a.repeats):
            rng.shuffle(order)
            for tool in order:
                start = time.perf_counter_ns()
                found, output_bytes, pages = runners[tool]()
                ms = (time.perf_counter_ns() - start) / 1e6
                checks = [
                    {"query_id": qid, "exact": found[qid] == expected[qid],
                     "false_positive": len(found[qid] - expected[qid]),
                     "false_negative": len(expected[qid] - found[qid])}
                    for qid in literals
                ]
                results["trials"].append({
                    "tool": tool, "trial": trial, "milliseconds": ms, "output_bytes": output_bytes, "pages": pages,
                    "exact_queries": sum(c["exact"] for c in checks), **stats[tool], "queries": checks,
                })
            a.output.write_text(json.dumps(results, indent=2) + "\n")
            print("completed trial", trial, flush=True)
    finally:
        if finder:
            finder.close()
    for tool in tools:
        rows = [r for r in results["trials"] if r["tool"] == tool and r["trial"] >= 0]
        exact = sum(all(c["exact"] for r in rows for c in r["queries"] if c["query_id"] == qid) for qid in literals)
        single = single_query_medians(a.single, tool)
        print(
            tool, "batch_median_ms", round(statistics.median(r["milliseconds"] for r in rows), 3),
            "exact_queries", exact, "/", len(literals),
            "single_query_sum_of_medians_ms", round(single, 3) if single is not None else "n/a",
        )


if __name__ == "__main__":
    main()
