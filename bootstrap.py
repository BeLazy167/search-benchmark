#!/usr/bin/env python3
"""Install pinned benchmark tools locally; does not change agent configuration."""

import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tarfile
import urllib.request
import zipfile

BASE = Path(__file__).resolve().parent


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def safe_zip_extract(archive_path, target):
    with zipfile.ZipFile(archive_path) as archive:
        for name in archive.namelist():
            if not (target / name).resolve().is_relative_to(target.resolve()):
                raise RuntimeError("Unsafe ZIP member: " + name)
        archive.extractall(target)


def install(asset, downloads):
    """Download, verify against the lock (and the upstream sidecar when present), then unpack."""
    archive_path = downloads / asset["name"]
    if not archive_path.exists():
        urllib.request.urlretrieve(asset["url"], archive_path)
    actual = sha256(archive_path)
    if actual != asset["sha256"]:
        raise RuntimeError("Checksum mismatch: " + asset["name"])
    if asset.get("sidecar_sha256"):
        with urllib.request.urlopen(asset["url"] + ".sha256", timeout=30) as response:
            if response.read().decode().split()[0] != actual:
                raise RuntimeError("Upstream sidecar mismatch: " + asset["name"])
    dest = BASE / asset["dest"]
    kind = asset["install"]
    if kind == "bin":
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(archive_path, dest)
        dest.chmod(0o755)
    elif kind == "tar":
        dest.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive_path) as archive:
            archive.extractall(dest, filter="data")
    elif kind in ("zip", "wheel"):
        if kind == "wheel" and dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True, exist_ok=True)
        safe_zip_extract(archive_path, dest)
        if kind == "zip":
            for binary in dest.iterdir():
                if binary.is_file():
                    binary.chmod(0o755)
    else:
        raise ValueError("Unknown install kind: " + kind)
    return {"url": asset["url"], "sha256": actual, "release": asset["release"]}


def main():
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise SystemExit(
            "This pinned bundle targets macOS arm64. Select and verify the equivalent platform assets before running elsewhere."
        )
    locked = json.loads((BASE / "tool-lock.json").read_text())["assets"]
    downloads = BASE / "tools/downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    # Deferred assets (fast_code_search, Probe) belong to install_deferred_tools.py.
    locked = [asset for asset in locked if not asset.get("deferred")]
    metadata = {asset["name"]: install(asset, downloads) for asset in locked}

    uv = shutil.which("uv")
    if not uv:
        raise SystemExit("uv is required to create the isolated Graphify environment")
    cache = subprocess.check_output([uv, "cache", "dir"], text=True).strip()
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "UV_CACHE_DIR": cache,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    venv = BASE / "graphify/.venv"
    if not venv.exists():
        subprocess.run([uv, "venv", "--python", "3.13", str(venv)], env=env, check=True)
    subprocess.run(
        # Every registry package carries SHA-256 hashes; Graphify itself is pinned by Git commit.
        [uv, "pip", "sync", "--verify-hashes", "--python", str(venv / "bin/python"),
         str(BASE / "graphify/requirements.lock")],
        env=env,
        check=True,
    )
    for asset in locked:
        if "binary" in asset:
            binary = BASE / asset["binary"]
            metadata[asset["tool"]] = {"path": str(binary), "sha256": sha256(binary)}
    cbm = metadata["codebase-memory-mcp"]
    cbm["version"] = subprocess.check_output(
        [cbm["path"], "--version"], text=True, env={"PATH": os.defpath}
    ).strip()
    (BASE / "tools.json").write_text(json.dumps(metadata, indent=2) + "\n")
    print("Pinned tools ready; existing agent configuration was not changed.")


if __name__ == "__main__":
    main()
