#!/usr/bin/env python3
"""Exact case-sensitive line matches, fixed committed corpus, independent oracle.

Each configuration answers search(query) -> (set of (path, line), output_bytes, pages).
One-time setup (index builds, corpus copies, SDK scans) is timed apart from queries.
"""

import argparse
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import platform
import random
import shutil
import statistics
import subprocess
import sys
import time
from typing import Callable

BASE = Path(__file__).resolve().parent
C_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}

GROUPS = {
    "october": ["ripgrep", "grep", "ugrep", "gnu-grep", "fff-sdk"],
    "ripgrep16": ["ripgrep-in0", "ripgrep-j1", "ripgrep-mmap", "ripgrep-no-mmap"],
    "qgrep": ["qgrep-indexed", "qgrep-brute"],
    "ugrep-index": ["ugrep-indexed"],
    "ugrep-threads": ["ugrep-j1"],
    "gnu-grep-utf8": ["gnu-grep-utf8"],
    "fff-settings": ["fff-sdk-no-content-indexing", "fff-sdk-no-mmap-cache"],
    "deferred": ["codesearch", "zoekt", "zoekt-max-trigrams", "probe", "probe-timeout-300"],
    # Needs work/fcs/corpus.fcsidx from `offline.py --loopback ... fcs_index.py` first.
    "fcs": ["fast-code-search"],
}


class ToolError(Exception):
    pass


@dataclass
class Config:
    search: Callable[[str], tuple]
    command: list
    binary: str | None = None
    version: list | None = None
    setup: dict = field(default_factory=dict)
    close: Callable[[], None] = lambda: None


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def run_cli(argv, cwd, env, strip="", stderr_is_error=False):
    proc = subprocess.run(argv, cwd=cwd, env=env, capture_output=True)
    if proc.returncode not in (0, 1) or (stderr_is_error and proc.stderr):
        raise ToolError(f"exited {proc.returncode}: {proc.stderr[:500]!r}")
    matches = set()
    for line in proc.stdout.split(b"\n"):
        if not line:
            continue
        try:
            path, number, _ = line.split(b":", 2)
            matches.add((path.decode().removeprefix(strip).removeprefix("./"), int(number)))
        except ValueError as error:
            raise ToolError(f"unparsed output line: {line[:200]!r}") from error
    return matches, len(proc.stdout), 1


def cli(argv, cwd, env=C_ENV, tail=lambda q: ["--", q, "."], **kw):
    return Config(
        search=lambda q: run_cli(argv + tail(q), cwd, env, **kw),
        command=argv,
        binary=argv[0],
        version=[argv[0], "--version"],
    )


def tool(name):
    return str((BASE / name).resolve())


def ripgrep_argv(ctx):
    binary = shutil.which("rg") or json.loads((BASE / "tools.json").read_text())["ripgrep"]["path"]
    if not binary:
        raise RuntimeError("rg missing from PATH")
    return [binary, "--no-config", "--hidden", "--no-ignore", "-F", "-n", "--no-heading", "--color", "never"]


def ugrep_argv(ctx):
    return [str(ctx.args.ugrep.resolve()), "--no-config", "--color=never", "-r", "-F", "-n", "-H"]


def gnu_grep_argv(ctx):
    return [str(ctx.args.gnu_grep.resolve()), "--color=never", "-r", "-F", "-n", "-H"]


def make_ripgrep_in0(ctx):
    paths = ctx.work / "paths.nul"
    paths.write_bytes(b"".join(f["path"].encode() + b"\0" for f in ctx.manifest["files"]))
    return cli(ripgrep_argv(ctx) + ["--in0", str(paths)], ctx.corpus, tail=lambda q: ["-e", q])


def make_qgrep(options):
    def make(ctx):
        binary = tool("tools/qgrep/qgrep")
        cfg = ctx.work / "qgrep" / "corpus.cfg"
        if "qgrep" not in ctx.shared:
            cfg.parent.mkdir(exist_ok=True)
            for old in cfg.parent.glob("corpus.*"):
                old.unlink()
            root = str(ctx.corpus)
            cfg.write_text("".join(f"file {root}/{f['path']}\n" for f in ctx.manifest["files"]))
            timings = {}
            for step in ("build", "unchanged_update"):
                start = time.perf_counter()
                proc = subprocess.run([binary, "update", str(cfg)], env=C_ENV, capture_output=True, text=True)
                timings[step + "_seconds"] = time.perf_counter() - start
                if proc.returncode:
                    raise RuntimeError("qgrep update failed: " + proc.stderr[-500:])
                timings[step + "_log_tail"] = proc.stdout.strip().splitlines()[-1:]
            timings["database_bytes"] = sum(p.stat().st_size for p in cfg.parent.glob("corpus.qg*"))
            timings["files_listed"] = len(ctx.manifest["files"])
            ctx.shared["qgrep"] = timings
        argv = [binary, "search", str(cfg), options]
        return Config(
            search=lambda q: run_cli(argv + [q], ctx.corpus, C_ENV, strip=str(ctx.corpus) + "/", stderr_is_error=True),
            command=argv,
            binary=binary,
            version=[binary, "help"],
            setup=ctx.shared["qgrep"],
        )
    return make


def make_ugrep_indexed(ctx):
    copy = ctx.args.ugrep_index_dir.resolve()
    marker = copy / ".search-benchmark-ugrep-copy"
    if copy.exists():
        if not marker.exists():
            raise RuntimeError(f"{copy} exists and is not a benchmark copy; refusing to replace it")
        shutil.rmtree(copy)
    start = time.perf_counter()
    shutil.copytree(ctx.corpus, copy, symlinks=True)
    copy_seconds = time.perf_counter() - start
    marker.write_text("Disposable ugrep-indexer copy of the benchmark corpus.\n")
    for f in ctx.manifest["files"]:
        if sha256(copy / f["path"]) != f["sha256"]:
            raise RuntimeError("ugrep copy differs from corpus: " + f["path"])
    indexer = str(ctx.args.ugrep.resolve().parent / "ugrep-indexer")
    start = time.perf_counter()
    build = subprocess.run([indexer, "."], cwd=copy, env=C_ENV, capture_output=True, text=True)
    index_seconds = time.perf_counter() - start
    check = subprocess.run([indexer, "--check", "."], cwd=copy, env=C_ENV, capture_output=True, text=True)
    if build.returncode or check.returncode or "fresh and up to date" not in check.stdout:
        raise RuntimeError("ugrep-indexer failed: " + (build.stdout + check.stdout)[-800:])
    config = cli(ugrep_argv(ctx) + ["--index"], copy)
    config.setup = {
        "copy_seconds_excluded": copy_seconds,
        "index_seconds": index_seconds,
        "index_bytes": sum(p.stat().st_size for p in copy.rglob("._UG#_Store")),
        "indexer_summary": [l.strip() for l in build.stdout.splitlines() if "indexed" in l or "noise" in l],
        "check": "fresh and up to date",
        "copy_path": str(copy),
    }
    return config


def make_fff(name, **options):
    def make(ctx):
        import fff

        cache = BASE / "fff" / ("cache" if name == "fff-sdk" else "cache-" + name)
        cache.mkdir(exist_ok=True)
        start = time.perf_counter()
        finder = fff.FileFinder(
            str(ctx.corpus),
            watch=False,
            frecency_db_path=str(cache / "frecency"),
            history_db_path=str(cache / "history"),
            **options,
        )
        if not finder.wait_for_scan_blocking(60000):
            raise RuntimeError("fff initial scan timed out")
        scan_seconds = time.perf_counter() - start
        warmup_seconds = None
        while time.perf_counter() - start < 120:
            if finder.scan_progress.is_warmup_complete:
                warmup_seconds = time.perf_counter() - start
                break
            time.sleep(0.005)

        def search(query):
            matches, cursor, pages, output_bytes = set(), None, 0, 0
            while True:
                r = finder.grep(
                    query,
                    mode="plain",
                    smart_case=False,
                    max_file_size=1048576,
                    max_matches_per_file=1000000,
                    page_limit=10000,
                    time_budget_ms=0,
                    cursor=cursor,
                )
                if r.regex_fallback_error:
                    raise ToolError(r.regex_fallback_error)
                prior = len(matches)
                for m in r.items:
                    matches.add((m.relative_path.removeprefix("./"), m.line_number))
                    output_bytes += len(f"{m.relative_path}:{m.line_number}:{m.line_content}\n".encode())
                pages += 1
                if not r.has_more:
                    return matches, output_bytes, pages
                if r.next_cursor() is None or pages > 10000 or len(matches) == prior:
                    raise ToolError("fff pagination made no progress")
                cursor = r.next_cursor()

        return Config(
            search=search,
            command=["fff.FileFinder", {"watch": False, **options}],
            setup={
                "scan_seconds": scan_seconds,
                "warmup_seconds": warmup_seconds,
                "scanned_files": finder.scan_progress.scanned_files_count,
                "fff_version": fff.__version__,
            },
            close=finder.close,
        )
    return make


def re2_escape(literal):
    return "".join("\\" + c if c in "\\.+*?()|[]{}^$" else c for c in literal)


def build_index(ctx, name, command, env):
    """Run a one-time index build, keep its log out of the results, return timing and log size."""
    index = ctx.work / name
    if index.exists():
        shutil.rmtree(index)
    index.mkdir()
    start = time.perf_counter()
    proc = subprocess.run(command(index), env=env, capture_output=True, text=True)
    seconds = time.perf_counter() - start
    (index.parent / (name + "-build.log")).write_text(proc.stdout + proc.stderr)
    if proc.returncode:
        raise RuntimeError(f"{name} index build exited {proc.returncode}; see work/{name}-build.log")
    return index, {
        "index_seconds": seconds,
        "index_bytes": sum(p.stat().st_size for p in index.rglob("*") if p.is_file()),
        "build_log_lines": len((proc.stdout + proc.stderr).splitlines()),
    }


def make_codesearch(ctx):
    bin_dir = BASE / "tools/codesearch/bin"
    env = {**C_ENV, "CSEARCHINDEX": str(ctx.work / "codesearch" / "csearchindex")}
    _, setup = build_index(ctx, "codesearch", lambda index: [str(bin_dir / "cindex"), str(ctx.corpus)], env)
    # cindex never sets index.LogSkip, so files it drops (a line over 2,000 bytes, more than
    # 20,000 trigrams) leave no log line; they show up only as false negatives.
    setup["skipped_files"] = "not reported by cindex v1.2.0"
    argv = [str(bin_dir / "csearch"), "-n"]
    config = cli(argv, ctx.corpus, env=env, tail=lambda q: [re2_escape(q)], strip=str(ctx.corpus) + "/")
    config.version, config.setup = None, setup
    return config


def make_zoekt(name, *index_flags):
    """Default zoekt-index skips files with more than 20,000 distinct trigrams; the tuned
    variant raises -max_trigram_count so every corpus file is indexed. A quoted query term
    is unescaped once and then read as a regex, and bare terms also match file names."""

    def make(ctx):
        bin_dir = BASE / "tools/zoekt/bin"
        index, setup = build_index(
            ctx, name,
            lambda index: [str(bin_dir / "zoekt-index"), "-disable_ctags", *index_flags, "-index", str(index), str(ctx.corpus)],
            C_ENV)
        setup["index_flags"] = list(index_flags)
        # zoekt-index -version prints usage and exits 1; the lock's commit pin is the version.
        lock = json.loads((BASE / "tool-lock.json").read_text())["source_checkouts"]
        setup["version"] = next(item["commit"] for item in lock if item["name"] == "zoekt")

        def query(literal):
            quoted = re2_escape(literal).replace("\\", "\\\\").replace('"', '\\"')
            return ['case:yes content:"' + quoted + '"']

        config = cli([str(bin_dir / "zoekt"), "-index_dir", str(index)], ctx.corpus, tail=query, stderr_is_error=True)
        config.version, config.setup = None, setup
        return config

    return make


def make_fast_code_search(ctx):
    """Search the saved index with `fcs --offline`, 1,000 hits per page, until a short page."""
    index = ctx.work / "fcs" / "corpus.fcsidx"
    if not index.exists():
        raise RuntimeError("missing work/fcs/corpus.fcsidx; run offline.py --loopback ... fcs_index.py first")
    binary = str(BASE / "tools/fast_code_search/fcs")
    argv = [binary, "search", "--offline", "--index-path", str(index), "-s", "-n", "1000", "--format", "vimgrep"]
    prefix = str(ctx.corpus) + "/"

    def search(query):
        matches, output_bytes, pages = set(), 0, 0
        while True:
            proc = subprocess.run(argv + ["--offset", str(pages * 1000), "--", query],
                                  cwd=ctx.corpus, env={**C_ENV, "HOME": str(ctx.work / "fcs")}, capture_output=True)
            if proc.returncode not in (0, 1):
                raise ToolError(f"exited {proc.returncode}: {proc.stderr[:500]!r}")
            lines = [l for l in proc.stdout.split(b"\n") if l]
            for line in lines:
                try:
                    path, number, _ = line.split(b":", 2)
                    matches.add((path.decode().removeprefix(prefix).removeprefix("./"), int(number)))
                except ValueError as error:
                    raise ToolError(f"unparsed output line: {line[:200]!r}") from error
            output_bytes += len(proc.stdout)
            pages += 1
            if len(lines) < 1000:
                return matches, output_bytes, pages
            if pages > 10000:
                raise ToolError("fcs pagination made no progress")

    setup = json.loads((ctx.work / "fcs" / "index-result.json").read_text())
    return Config(search=search, command=argv, binary=binary, version=[binary, "--version"], setup=setup)


def make_probe(ctx, timeout=None):
    """Probe returns ranked code blocks, not lines. Score every line inside a returned block,
    so exact sets are unlikely; true positives still show how much of the oracle it covers."""
    binary = str(BASE / "tools/probe/probe-v0.5.0-aarch64-apple-darwin/probe")
    argv = [binary, "search", "--exact", "--allow-tests", "--format", "json"]
    if timeout:
        argv += ["--timeout", str(timeout)]

    def search(query):
        proc = subprocess.run(argv + ["--", query, "."], cwd=ctx.corpus, env=C_ENV, capture_output=True)
        if proc.returncode:
            raise ToolError(f"exited {proc.returncode}: {proc.stderr[:500]!r}")
        start = proc.stdout.find(b"{")
        if start < 0:
            raise ToolError("no JSON in output")
        matches = set()
        for block in json.loads(proc.stdout[start:])["results"]:
            first, last = block["lines"]
            path = block["file"].removeprefix("./")
            matches.update((path, n) for n in range(first, last + 1))
        return matches, len(proc.stdout), 1

    return Config(search=search, command=argv, binary=binary, version=[binary, "--version"],
                  setup={"scoring": "every line of each returned code block; --exact is case-insensitive"})


FACTORIES = {
    "ripgrep": lambda ctx: cli(ripgrep_argv(ctx), ctx.corpus),
    "grep": lambda ctx: cli(["/usr/bin/grep", "-r", "-F", "-n", "-H"], ctx.corpus),
    "ugrep": lambda ctx: cli(ugrep_argv(ctx), ctx.corpus),
    "gnu-grep": lambda ctx: cli(gnu_grep_argv(ctx), ctx.corpus),
    "fff-sdk": make_fff("fff-sdk"),
    "ripgrep-in0": make_ripgrep_in0,
    "ripgrep-j1": lambda ctx: cli(ripgrep_argv(ctx) + ["-j", "1"], ctx.corpus),
    "ripgrep-mmap": lambda ctx: cli(ripgrep_argv(ctx) + ["--mmap"], ctx.corpus),
    "ripgrep-no-mmap": lambda ctx: cli(ripgrep_argv(ctx) + ["--no-mmap"], ctx.corpus),
    "qgrep-indexed": make_qgrep("l"),
    "qgrep-brute": make_qgrep("b l"),
    "ugrep-indexed": make_ugrep_indexed,
    "ugrep-j1": lambda ctx: cli(ugrep_argv(ctx) + ["-J1"], ctx.corpus),
    "gnu-grep-utf8": lambda ctx: cli(gnu_grep_argv(ctx), ctx.corpus, env={**C_ENV, "LC_ALL": "en_US.UTF-8"}),
    "fff-sdk-no-content-indexing": make_fff("fff-sdk-no-content-indexing", enable_content_indexing=False),
    "fff-sdk-no-mmap-cache": make_fff("fff-sdk-no-mmap-cache", enable_mmap_cache=False),
    "codesearch": make_codesearch,
    "zoekt": make_zoekt("zoekt"),
    "zoekt-max-trigrams": make_zoekt("zoekt-max-trigrams", "-max_trigram_count", "1000000"),
    "probe": make_probe,
    "probe-timeout-300": lambda ctx: make_probe(ctx, timeout=300),
    "fast-code-search": make_fast_code_search,
}


def select(spec, parser):
    names = []
    for item in spec.split(","):
        for name in GROUPS.get(item, [item]):
            if name not in FACTORIES:
                parser.error(f"unknown config or group {item!r}; groups: {', '.join(GROUPS)}")
            if name not in names:
                names.append(name)
    return names


def verify_corpus(corpus, manifest):
    for f in manifest["files"]:
        if sha256(corpus / f["path"]) != f["sha256"]:
            raise RuntimeError("Corpus changed: " + f["path"])
    expected_paths = {f["path"] for f in manifest["files"]}
    actual_paths = {f.relative_to(corpus).as_posix() for f in corpus.rglob("*") if f.is_file()}
    if actual_paths != expected_paths:
        raise RuntimeError("Unexpected or missing corpus files: " + str(sorted(actual_paths ^ expected_paths)[:10]))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--repeats", type=int, default=7)
    p.add_argument("--smoke", action="store_true")
    p.add_argument("--configs", default="october", help="comma-separated configs or groups: " + ", ".join(GROUPS))
    p.add_argument("--ugrep", type=Path, default=BASE / "tools/ugrep/bin/ugrep", help="ugrep executable")
    p.add_argument("--gnu-grep", type=Path, default=BASE / "tools/grep/bin/grep", help="GNU grep executable")
    p.add_argument("--ugrep-index-dir", type=Path, default=BASE.parent / (BASE.name + "-ugrep-index"),
                   help="disposable corpus copy for ugrep-indexer, outside the checkout")
    p.add_argument("--output", type=Path,
                   help="default text-results.json for october, else text-results-<configs>.json "
                   "(publish_results.py reads only the October tools)")
    a = p.parse_args()
    if a.repeats < 1:
        p.error("--repeats must be positive")
    names = select(a.configs, p)
    if a.output is None:
        suffix = "" if a.configs == "october" else "-" + a.configs.replace(",", "+")
        a.output = BASE / f"text-results{suffix}.json"
    corpus = BASE / "corpus"
    manifest = json.loads((BASE / "manifest.json").read_text())
    verify_corpus(corpus, manifest)
    queries = json.loads((BASE / "queries.json").read_text())
    if a.smoke:
        queries = queries[:2]
    sys.path.insert(0, str(BASE / "fff/sdk"))
    work = BASE / "work"
    work.mkdir(exist_ok=True)

    class Ctx:
        pass

    ctx = Ctx()
    ctx.args, ctx.corpus, ctx.manifest, ctx.work, ctx.shared = a, corpus.resolve(), manifest, work, {}
    configs = {}
    results = {
        "corpus_sha256": manifest["corpus_sha256"],
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "load_average_at_start": os.getloadavg(),
        "python": platform.python_version(),
        "configs": names,
        "timing_boundary": "CLI process+capture+parse; SDK call+normalize; correctness comparison excluded; "
        "setup/index time recorded separately under 'setup'; fff queries start after scan and warmup; "
        "warm OS cache, no disk-cache purge; RIPGREP_THREADS unset",
        "commands": {},
        "versions": {},
        "setup": {},
        "trials": [],
    }
    try:
        for name in names:
            start = time.perf_counter()
            configs[name] = FACTORIES[name](ctx)
            results["setup"][name] = {"total_seconds": time.perf_counter() - start, **configs[name].setup}
            results["commands"][name] = configs[name].command
            if configs[name].version:
                proc = subprocess.run(configs[name].version, env=C_ENV, capture_output=True, text=True)
                results["versions"][name] = ((proc.stdout + proc.stderr).splitlines() or [""])[0]
            if configs[name].binary:
                results["versions"][name + "_sha256"] = sha256(configs[name].binary)
            print("ready", name, json.dumps(results["setup"][name], default=str)[:300], flush=True)
        if "fff-sdk" in configs:
            results["fff_version"] = configs["fff-sdk"].setup["fff_version"]
            results["fff_initial_scan_seconds"] = configs["fff-sdk"].setup["scan_seconds"]
        tasks = [(name, q) for name in names for q in queries]
        rng = random.Random(617)
        for trial in range(-1, a.repeats):
            rng.shuffle(tasks)
            for name, q in tasks:
                error = None
                start = time.perf_counter_ns()
                try:
                    actual, output_bytes, pages = configs[name].search(q["query"])
                except ToolError as e:
                    actual, output_bytes, pages, error = set(), 0, 0, str(e)
                ms = (time.perf_counter_ns() - start) / 1e6
                expected = {(x["path"], x["line"]) for x in q["expected"]}
                fp, fn = actual - expected, expected - actual
                row = {
                    "tool": name,
                    "query_id": q["id"],
                    "trial": trial,
                    "milliseconds": ms,
                    "match_count": len(actual),
                    "expected_count": len(expected),
                    "true_positive": len(actual & expected),
                    "false_positive": len(fp),
                    "false_negative": len(fn),
                    "exact": actual == expected and error is None,
                    "output_bytes": output_bytes,
                    "pages": pages,
                    "extra_examples": sorted(fp)[:5],
                    "missing_examples": sorted(fn)[:5],
                }
                if error:
                    row["error"] = error
                results["trials"].append(row)
            a.output.write_text(json.dumps(results, indent=2) + "\n")
            print("completed trial", trial, flush=True)
    finally:
        for config in configs.values():
            config.close()
    for name in names:
        rows = [r for r in results["trials"] if r["tool"] == name and r["trial"] >= 0]
        exact = sum(all(r["exact"] for r in rows if r["query_id"] == q["id"]) for q in queries)
        print(
            name,
            "median_ms", round(statistics.median(r["milliseconds"] for r in rows), 3),
            "exact_queries", exact, "/", len(queries),
            "errors", sum("error" in r for r in rows),
            "fp", sum(r["false_positive"] for r in rows),
            "fn", sum(r["false_negative"] for r in rows),
        )


if __name__ == "__main__":
    main()
