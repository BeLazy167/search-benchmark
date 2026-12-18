#!/usr/bin/env python3
"""Measure pinned fff MCP behavior including pagination and exact-match loss."""

import argparse
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import tempfile
import time
from mcp_client import Client, text_result

BASE = Path(__file__).resolve().parent
# A literal miss still lists fuzzy suggestions under this label; they are not matches.
APPROXIMATE = re.compile(r"^0 exact matches\. \d+ approximate:")
MODES = {
    "default": {
        "tool": "fff-mcp",
        "output": "fff/mcp-results.json",
        "args": {"context": 1, "maxResults": 1000000},
        "skip_approximate": False,
        "semantics": "October request: auto mode, smart case, fuzzy fallback counted as returned matches",
    },
    "literal": {
        "tool": "fff-mcp-literal",
        "output": "fff/mcp-literal-results.json",
        "args": {"mode": "literal", "case": "sensitive", "context": 0,
                 "maxResults": 1000000, "definitions_only": False},
        "skip_approximate": True,
        "semantics": "explicit literal, case-sensitive, no context; labelled approximate suggestions excluded",
    },
}


# Startup flags from fff 0.12; "default" keeps eager warmup with the content index.
STARTUPS = {
    "default": [],
    "no-warmup-content-indexing": ["--no-warmup", "--content-indexing"],
    "no-warmup-no-content-indexing": ["--no-warmup", "--no-content-indexing"],
}


def make_client(corpus, extra=()):
    out = BASE / "fff"
    prefix = [] if os.environ.get("SEARCH_BENCHMARK_OFFLINE") == "1" else [
        "/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)(deny network*)"
    ]
    cmd = prefix + [
        str(out / "fff-mcp"),
        "--no-update-check",
        "--no-watch",
        *extra,
        "--frecency-db",
        str(out / "mcp-frecency"),
        "--history-db",
        str(out / "mcp-history"),
        "--log-file",
        str(out / "mcp.log"),
        str(corpus),
    ]
    return Client(
        cmd,
        {"PATH": "/usr/bin:/bin"},
        str(corpus),
        out / "benchmark-mcp.stderr.txt",
    )


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--repeats", type=int, default=7)
    p.add_argument(
        "--mode",
        choices=sorted(MODES),
        default="default",
        help="default repeats the October request; literal asks for exact, case-sensitive matches",
    )
    p.add_argument("--startup", choices=sorted(STARTUPS), default="default",
                   help="server warmup and content-index flags; non-default values need --mode literal")
    a = p.parse_args()
    if a.repeats < 1:
        p.error("--repeats must be positive")
    if a.startup != "default" and a.mode != "literal":
        p.error("--startup variants are measured in literal mode only")
    paths = {
        f["path"] for f in json.loads((BASE / "manifest.json").read_text())["files"]
    }
    queries = json.loads((BASE / "queries.json").read_text())
    # fff MCP resolves a containing Git root. Copy outside this checkout so
    # the benchmark does not accidentally search the benchmark repository.
    temporary = tempfile.TemporaryDirectory(prefix="fff-corpus-", dir="/private/tmp")
    corpus = Path(temporary.name) / "corpus"
    shutil.copytree(BASE / "corpus", corpus)
    start = time.perf_counter()
    client = make_client(corpus, STARTUPS[a.startup])
    mode = dict(MODES[a.mode])
    if a.startup != "default":
        mode["tool"] += "-" + a.startup
        mode["output"] = mode["output"].replace("-results.json", "-" + a.startup + "-results.json")
    result = {
        "tool": mode["tool"],
        "version": subprocess.run(
            [str(BASE / "fff/fff-mcp"), "--version"], capture_output=True, text=True
        ).stdout.strip(),
        "initialize_seconds": time.perf_counter() - start,
        "semantics": mode["semantics"],
        "request": mode["args"],
        "server_flags": STARTUPS[a.startup],
        "trials": [],
    }
    rng = random.Random(617)
    try:
        for trial in range(-1, a.repeats):
            rng.shuffle(queries)
            for q in queries:
                start = time.perf_counter_ns()
                cursor = None
                seen_cursors = set()
                actual = set()
                size = 0
                pages = 0
                while True:
                    args = {"query": q["query"], **mode["args"]}
                    if cursor:
                        args["cursor"] = cursor
                    text = text_result(client.call("grep", args))
                    size += len(text.encode())
                    pages += 1
                    if mode["skip_approximate"] and APPROXIMATE.match(text):
                        break
                    current = None
                    for line in text.split("\n"):
                        candidate = re.split(r" \(| - | git:", line, maxsplit=1)[0]
                        if candidate in paths:
                            current = candidate
                        m = re.match(r"^\s+(\d+):", line)
                        if m and current:
                            actual.add((current, int(m[1])))
                    m = re.search(r"^cursor:\s*(\S+)", text, re.M)
                    if not m:
                        break
                    cursor = m[1]
                    if cursor in seen_cursors or pages > 10000:
                        raise RuntimeError("MCP cursor loop")
                    seen_cursors.add(cursor)
                elapsed = (time.perf_counter_ns() - start) / 1e6
                result.setdefault("first_query_milliseconds", elapsed)
                expected = {(x["path"], x["line"]) for x in q["expected"]}
                result["trials"].append(
                    {
                        "query_id": q["id"],
                        "trial": trial,
                        "milliseconds": elapsed,
                        "pages": pages,
                        "output_bytes": size,
                        "expected_count": len(expected),
                        "actual_count": len(actual),
                        "true_positive": len(actual & expected),
                        "false_positive": len(actual - expected),
                        "false_negative": len(expected - actual),
                        "exact": actual == expected,
                        "extra_examples": sorted(actual - expected)[:5],
                        "missing_examples": sorted(expected - actual)[:5],
                    }
                )
            (BASE / mode["output"]).write_text(json.dumps(result, indent=2))
            print("fff MCP trial", trial, flush=True)
        for q in json.loads((BASE / "relationships.json").read_text()) if a.mode == "default" else []:
            text = text_result(
                client.call(
                    "grep",
                    {
                        "query": q["path"] + " " + q["symbol"],
                        "context": 40,
                        "maxResults": 1000,
                    },
                )
            )
            out = BASE / "qa-evidence/fff-mcp"
            out.mkdir(parents=True, exist_ok=True)
            (out / (q["id"] + ".txt")).write_text(text)
    finally:
        client.close()
        temporary.cleanup()


if __name__ == "__main__":
    main()
