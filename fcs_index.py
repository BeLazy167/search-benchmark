#!/usr/bin/env python3
"""Build the fast_code_search index for the corpus, then stop the server.

The server refuses to index without a listening port, so run this one step with
`python3 offline.py --loopback ...` (TCP on localhost only). Queries then read the
saved index with `fcs --offline` under the default no-network profile.
"""

import json
from pathlib import Path
import subprocess
import time

BASE = Path(__file__).resolve().parent
TOOL = BASE / "tools/fast_code_search"


def main():
    work = BASE / "work/fcs"
    work.mkdir(parents=True, exist_ok=True)
    index = work / "corpus.fcsidx"
    for old in work.glob("corpus.fcsidx*"):
        old.unlink()
    config = work / "fast_code_search.toml"
    config.write_text(
        "[server]\n"
        'address = "127.0.0.1:18930"\n'
        'web_address = "127.0.0.1:18931"\n'
        "[search]\n"
        "max_page_offset = 0\n"
        "max_match_budget = 100000000\n"
        "[indexer]\n"
        f"paths = [{json.dumps(str((BASE / 'corpus').resolve()))}]\n"
        "respect_gitignore = false\n"
        "exclude_patterns = []\n"
        f"index_path = {json.dumps(str(index))}\n"
        "save_after_build = true\n"
        "watch = false\n"
    )
    log = (work / "server.log").open("w")
    start = time.perf_counter()
    server = subprocess.Popen(
        [str(TOOL / "fast_code_search_server"), "-c", str(config), "--no-grpc"],
        env={"PATH": "/usr/bin:/bin", "HOME": str(work), "NO_COLOR": "1"},
        stdout=log, stderr=subprocess.STDOUT,
    )
    try:
        # The save is atomic, so the final file appears only when the index is complete.
        while not index.exists():
            if server.poll() is not None:
                raise SystemExit(f"server exited {server.returncode} before saving; see {work / 'server.log'}")
            if time.perf_counter() - start > 1800:
                raise SystemExit("index not saved within 30 minutes")
            time.sleep(0.05)
        seconds = time.perf_counter() - start
    finally:
        server.terminate()
        server.wait(timeout=30)
    result = {"index_seconds": seconds, "index_bytes": index.stat().st_size,
              "network": "TCP on localhost only during this build; queries run with networking denied"}
    (work / "index-result.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
