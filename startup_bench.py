#!/usr/bin/env python3
"""No-op CLI startup cost (version or help output) per tool, measured by hyperfine without a shell.

This is a diagnostic beside the query timings: it shows how much of a fresh-process query
is process start. Hyperfine supplies no result oracle; each command must exit 0.
"""

import argparse
import json
from pathlib import Path
import subprocess

BASE = Path(__file__).resolve().parent
HYPERFINE = "/opt/homebrew/bin/hyperfine"
COMMANDS = {
    "noop-true": ["/usr/bin/true"],
    "ripgrep": ["tools/ripgrep-16.0.0-aarch64-apple-darwin/rg", "--version"],
    "grep": ["/usr/bin/grep", "--version"],
    "gnu-grep": ["tools/grep/bin/grep", "--version"],
    "ugrep": ["tools/ugrep/bin/ugrep", "--version"],
    "ugrep-indexer": ["tools/ugrep/bin/ugrep-indexer", "--version"],
    "qgrep": ["tools/qgrep/qgrep", "help"],
    "ast-grep": ["tools/ast-grep/ast-grep", "--version"],
    "tree-sitter": ["tools/tree-sitter/tree-sitter", "--version"],
    "ctags": ["tools/ctags/bin/ctags", "--version"],
    "readtags": ["tools/ctags/bin/readtags", "--version"],
    "fff-mcp": ["fff/fff-mcp", "--version"],
    "codebase-memory-mcp": ["tools/codebase-memory-mcp", "--version"],
}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--runs", type=int, help="fixed run count; default lets hyperfine choose")
    p.add_argument("--output", type=Path, default=BASE / "startup-results.json")
    a = p.parse_args()
    names, missing, argv = [], {}, [HYPERFINE, "--warmup", "3", "--shell=none", "--style", "basic"]
    if a.runs:
        argv += ["--runs", str(a.runs)]
    for name, command in COMMANDS.items():
        binary = command[0] if command[0].startswith("/") else str(BASE / command[0])
        if not Path(binary).is_file():
            missing[name] = "not installed: " + binary
            continue
        probe = subprocess.run([binary, *command[1:]], capture_output=True, stdin=subprocess.DEVNULL, timeout=30)
        if probe.returncode:
            missing[name] = f"exited {probe.returncode}"
            continue
        names.append(name)
        argv += ["-n", name, " ".join([binary, *command[1:]])]
    raw = BASE / "work" / "hyperfine-startup.json"
    raw.parent.mkdir(exist_ok=True)
    subprocess.run(argv + ["--export-json", str(raw)], check=True)
    data = json.loads(raw.read_text())
    data["skipped"] = missing
    a.output.write_text(json.dumps(data, indent=2) + "\n")
    for r in data["results"]:
        print(r["command"], "median_ms", round(r["median"] * 1000, 3), "runs", len(r["times"]))
    for name, why in missing.items():
        print(name, "skipped:", why)


if __name__ == "__main__":
    main()
