#!/usr/bin/env python3
"""Same-file structural call patterns in all scopes, not graph caller resolution.

Time process startup, capture, output parsing and byte-position extraction only.
Oracle preparation, query files and correctness comparisons are outside the timing boundary.
"""

import argparse
import ast
import json
import math
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile
import time

BASE = Path(__file__).resolve().parent
# Python's AST also records `(name)()` and `((name))()` as calls to `name`, so the callee may
# sit inside one or two parenthesized expressions.
TS_CALLEE = ('[(identifier) @name (parenthesized_expression (identifier) @name) '
             '(parenthesized_expression (parenthesized_expression (identifier) @name))]')
TS_QUERY = '((call function: ' + TS_CALLEE + ') @call (#eq? @name "{}"))\n'
TS_BATCH_QUERY = '((call function: ' + TS_CALLEE + ') @call (#any-of? @name {}))\n'
# Multi-line captures print "capture: call," without the "N - " index and text.
TS_CAPTURE = re.compile(rb"capture: (?:\d+ - )?call, start: \((\d+), (\d+)\), end: \((\d+), (\d+)\)")


def oracle(source, symbol):
    starts = [0]
    for line in source.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    return {
        (starts[node.lineno - 1] + node.col_offset,
         starts[node.end_lineno - 1] + node.end_col_offset)
        for node in ast.walk(ast.parse(source.decode("utf-8")))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id == symbol
    }


def search(binary, path, symbol, timeout):
    proc = subprocess.run(
        [str(binary), "run", "--lang", "python", "--pattern",
         symbol + "($$$ARGS)", "--json=compact", str(path)],
        capture_output=True, timeout=timeout,
    )
    if proc.returncode not in (0, 1):
        raise ValueError("ast-grep failed")
    rows = json.loads(proc.stdout)
    if not isinstance(rows, list):
        raise ValueError("expected an ast-grep JSON array")
    positions = set()
    for row in rows:
        offsets = row["range"]["byteOffset"]
        start, end = offsets["start"], offsets["end"]
        if type(start) is not int or type(end) is not int or not 0 <= start < end:
            raise ValueError("invalid byte offsets")
        positions.add((start, end))
    return positions, len(proc.stdout)


def search_tree_sitter(binary, library, query_file, path, timeout):
    """Tree-sitter reports (row, byte column); rows count b"\\n", so map them with the file's bytes."""
    proc = subprocess.run(
        [str(binary), "query", "--lib-path", str(library), "--lang-name", "python",
         str(query_file), str(path)],
        capture_output=True, timeout=timeout,
    )
    if proc.returncode != 0 or proc.stderr.strip():
        raise ValueError("tree-sitter failed")
    starts = [0]
    for line in path.read_bytes().split(b"\n"):
        starts.append(starts[-1] + len(line) + 1)
    positions = {
        (starts[int(r1)] + int(c1), starts[int(r2)] + int(c2))
        for r1, c1, r2, c2 in TS_CAPTURE.findall(proc.stdout)
    }
    return positions, len(proc.stdout)


def search_tree_sitter_batch(binary, library, query_file, paths, timeout):
    """One process for every task file. Each match block holds a call range and its callee name."""
    proc = subprocess.run(
        [str(binary), "query", "--lib-path", str(library), "--lang-name", "python",
         str(query_file), *[str(p) for p in paths]],
        capture_output=True, timeout=timeout,
    )
    if proc.returncode != 0 or proc.stderr.strip():
        raise ValueError("tree-sitter failed")
    starts = {}
    for path in paths:
        offsets = [0]
        for line in path.read_bytes().split(b"\n"):
            offsets.append(offsets[-1] + len(line) + 1)
        starts[str(path).encode()] = offsets
    found, current, call = {}, None, None
    for line in proc.stdout.split(b"\n"):
        if line and not line.startswith(b" "):
            current, call = line.strip(), None
            if current not in starts:
                raise ValueError("unexpected file header")
            continue
        m = TS_CAPTURE.search(line)
        if m:
            r1, c1, r2, c2 = (int(x) for x in m.groups())
            offsets = starts[current]
            call = (offsets[r1] + c1, offsets[r2] + c2)
            continue
        name = re.search(rb"capture: \d+ - name, .*text: `([^`]*)`", line)
        if name and call is not None:
            found.setdefault((current.decode(), name[1].decode()), set()).add(call)
            call = None
    return found, len(proc.stdout)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=7)
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--tool", choices=["ast-grep", "tree-sitter", "tree-sitter-batch"], default="ast-grep")
    parser.add_argument("--output", type=Path,
                        help="default ast-results.json for ast-grep, ast-results-tree-sitter.json otherwise")
    args = parser.parse_args(argv)
    if args.output is None:
        args.output = BASE / ("ast-results.json" if args.tool == "ast-grep" else f"ast-results-{args.tool}.json")
    if args.repeats < 1 or not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("repeats and timeout must be positive and finite")
    try:
        tasks = []
        corpus = (BASE / "corpus").resolve()
        for task in json.loads((BASE / "relationships.json").read_bytes()):
            path = (corpus / task["path"]).resolve()
            symbol = task["symbol"]
            if not path.is_relative_to(corpus) or not symbol.isidentifier():
                raise ValueError("invalid task")
            tasks.append((task["id"], path, symbol, oracle(path.read_bytes(), symbol)))
        results = {"tool": args.tool, "trials": []}
        rng = random.Random(617)
        if args.tool == "tree-sitter-batch":
            return run_batch(args, tasks)
        if args.tool == "ast-grep":
            binary = BASE / "tools/ast-grep/ast-grep"
            run = lambda path, symbol: search(binary, path, symbol, args.timeout)
        else:
            query_dir = Path(tempfile.mkdtemp(prefix="ast-bench-"))
            for symbol in {task[2] for task in tasks}:
                (query_dir / (symbol + ".scm")).write_text(TS_QUERY.format(symbol))
            binary, library = BASE / "tools/tree-sitter/tree-sitter", BASE / "tools/tree-sitter-python.dylib"
            results["query"] = TS_QUERY
            run = lambda path, symbol: search_tree_sitter(
                binary, library, query_dir / (symbol + ".scm"), path, args.timeout)
        for trial in range(-1, args.repeats):
            rng.shuffle(tasks)
            for identifier, path, symbol, expected in tasks:
                start = time.perf_counter_ns()
                actual, output_bytes = run(path, symbol)
                milliseconds = (time.perf_counter_ns() - start) / 1e6
                results["trials"].append({
                    "tool": args.tool, "query_id": identifier, "trial": trial,
                    "milliseconds": milliseconds, "exact": actual == expected,
                    "false_positive": len(actual - expected),
                    "false_negative": len(expected - actual),
                    "true_positive": len(actual & expected),
                    "expected_count": len(expected), "match_count": len(actual),
                    "output_bytes": output_bytes,
                })
        args.output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, SyntaxError,
            subprocess.TimeoutExpired):
        print("ast_bench: benchmark failed; check inputs and " + args.tool, file=sys.stderr)
        return 2
    return 0


def run_batch(args, tasks):
    """All 12 tasks in one Tree-sitter process per repetition; each task is still checked alone."""
    query_dir = Path(tempfile.mkdtemp(prefix="ast-bench-"))
    names = sorted({task[2] for task in tasks})
    query_file = query_dir / "batch.scm"
    query_file.write_text(TS_BATCH_QUERY.format(" ".join('"' + n + '"' for n in names)))
    binary, library = BASE / "tools/tree-sitter/tree-sitter", BASE / "tools/tree-sitter-python.dylib"
    paths = sorted({task[1] for task in tasks})
    results = {"tool": args.tool, "query": query_file.read_text(), "task_count": len(tasks), "trials": []}
    for trial in range(-1, args.repeats):
        start = time.perf_counter_ns()
        found, output_bytes = search_tree_sitter_batch(binary, library, query_file, paths, args.timeout)
        milliseconds = (time.perf_counter_ns() - start) / 1e6
        checks = []
        for identifier, path, symbol, expected in tasks:
            actual = found.get((str(path), symbol), set())
            checks.append({"query_id": identifier, "exact": actual == expected,
                           "false_positive": len(actual - expected), "false_negative": len(expected - actual)})
        results["trials"].append({"tool": args.tool, "trial": trial, "milliseconds": milliseconds,
                                  "output_bytes": output_bytes, "queries": checks})
    args.output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
