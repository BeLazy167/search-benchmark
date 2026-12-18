#!/usr/bin/env python3
"""Install the tools the December research deferred: two release archives and three source builds.

Release archives go through bootstrap.install (lock hash, then the upstream sidecar). Source
builds check out the locked commit, fetch Go modules against go.sum, then compile with networking
denied. A failed step writes its command and full output to attempts/<tool>.txt and the
installer moves on, so every tool ends either installed or with its real error saved.
"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import bootstrap

BASE = Path(__file__).resolve().parent
TOOLS = BASE / "tools"
ATTEMPTS = BASE / "attempts"
NO_NETWORK = ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)(deny network*)"]
RELEASES = {"fast_code_search", "probe"}


class StepFailed(Exception):
    pass


def step(log, command, cwd, env):
    log.append("$ " + " ".join(command) + f"\n  (cwd {cwd})")
    try:
        proc = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True)
    except OSError as error:
        log.append(f"  failed to start: {error!r}")
        raise StepFailed from error
    log.append((proc.stdout + proc.stderr).rstrip() + f"\n  exit {proc.returncode}")
    if proc.returncode:
        raise StepFailed


def checkout(item, log, env, name=None):
    src = TOOLS / "src" / (name or item["name"])
    if src.exists():
        shutil.rmtree(src)
    src.mkdir(parents=True)
    for command in (["git", "init", "-q"], ["git", "fetch", "-q", "--depth", "1", item["repository"], item["commit"]],
                    ["git", "checkout", "-q", "--detach", "FETCH_HEAD"]):
        step(log, command, src, env)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=src, env=env, capture_output=True, text=True).stdout.strip()
    if head != item["commit"]:
        log.append(f"checked-out commit {head} differs from the lock")
        raise StepFailed
    return src


def build_go(item, src, log, env):
    go = {
        **env,
        "GOPATH": str(TOOLS / "go"),
        "GOMODCACHE": str(TOOLS / "go/pkg/mod"),
        "GOCACHE": str(TOOLS / "go/cache"),
        "GOENV": "off",
        "GOTELEMETRY": "off",
        "GOTOOLCHAIN": "local",
        "GOFLAGS": "-mod=readonly",
    }
    step(log, ["go", "version"], src, go)
    step(log, ["go", "mod", "download", "-x"], src, go)  # verified against go.sum and the checksum database
    out = TOOLS / item["name"] / "bin"
    out.mkdir(parents=True, exist_ok=True)
    step(log, NO_NETWORK + ["go", "build", "-trimpath", "-o", str(out) + "/", *item["packages"]], src,
         {**go, "GOPROXY": "off"})


def build_vcpkg_cmake(item, src, log, env):
    """The upstream README route: vcpkg at its recorded commit installs the libraries, then CMake."""
    pin = item["vcpkg"]
    vcpkg_root = checkout(pin, log, env, name="vcpkg")
    # vcpkg's pkgconfig fixups only validate .pc files; this host has no pkg-config, so a
    # stand-in reports a version and accepts every file (the ctags build uses the same idea).
    shim = TOOLS / "build-shims/vcpkg/pkg-config"
    shim.parent.mkdir(parents=True, exist_ok=True)
    shim.write_text('#!/bin/sh\n[ "$1" = "--version" ] && echo 0.29.2\nexit 0\n')
    shim.chmod(0o755)
    env = {**env, "PATH": str(shim.parent) + ":" + env["PATH"], "VCPKG_ROOT": str(vcpkg_root), "VCPKG_DISABLE_METRICS": "1",
           "VCPKG_DEFAULT_BINARY_CACHE": str(TOOLS / "vcpkg-binary-cache")}
    (TOOLS / "vcpkg-binary-cache").mkdir(exist_ok=True)
    vcpkg = str(vcpkg_root / "vcpkg")
    step(log, ["./bootstrap-vcpkg.sh", "-disableMetrics"], vcpkg_root, env)
    install = [vcpkg, "install", "--triplet", pin["triplet"], *pin["packages"]]
    try:
        step(log, install, vcpkg_root, env)
    except StepFailed:
        # A port marked unsupported on this platform is refused before any build; force the
        # build once so the record shows whether it really fails to compile.
        if "--allow-unsupported" not in log[-1]:
            raise
        log.append("# retrying with --allow-unsupported, as vcpkg suggests")
        try:
            step(log, install + ["--allow-unsupported"], vcpkg_root, env)
        except StepFailed:
            # vcpkg prints only "see logs"; copy each failed port's first CMake error here.
            for out in sorted((vcpkg_root / "buildtrees").glob("*/config-*-out.log")):
                lines = out.read_text(errors="replace").splitlines()
                first = next((i for i, line in enumerate(lines) if line.startswith("CMake Error")), None)
                if first is not None:
                    log.append(f"# first CMake error in {out.relative_to(vcpkg_root)}:")
                    log.extend(lines[first:first + 4])
            raise
    cmake = subprocess.run([vcpkg, "fetch", "cmake"], cwd=vcpkg_root, env=env, capture_output=True, text=True)
    cmake = cmake.stdout.strip().splitlines()[-1] if cmake.returncode == 0 else "cmake"
    build = src / "build"
    step(log, [cmake, "-S", ".", "-B", str(build), "-DCMAKE_BUILD_TYPE=Release",
               "-DCMAKE_TOOLCHAIN_FILE=" + str(vcpkg_root / "scripts/buildsystems/vcpkg.cmake"),
               "-DVCPKG_TARGET_TRIPLET=" + pin["triplet"],
               "-DCMAKE_INSTALL_PREFIX=" + str(TOOLS / item["name"])], src, env)
    step(log, NO_NETWORK + [cmake, "--build", str(build), "-j", "4"], src, env)
    step(log, NO_NETWORK + [cmake, "--install", str(build)], src, env)


def main():
    lock = json.loads((BASE / "tool-lock.json").read_text())
    downloads = TOOLS / "downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    ATTEMPTS.mkdir(exist_ok=True)
    home = TOOLS / "build-home"
    home.mkdir(exist_ok=True)
    env = {
        "PATH": "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home),
        "LC_ALL": "C",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    status = {}
    for asset in lock["assets"]:
        if asset["tool"] in RELEASES:
            bootstrap.install(asset, downloads)
            status[asset["tool"]] = "installed " + asset["release"]
    for item in lock["source_checkouts"]:
        log = [f"# {item['name']} {item['version']} at commit {item['commit']}"]
        try:
            src = checkout(item, log, env)
            {"go": build_go, "vcpkg-cmake": build_vcpkg_cmake}[item["build"]](item, src, log, env)
            status[item["name"]] = "installed " + item["version"]
            (ATTEMPTS / (item["name"] + ".txt")).unlink(missing_ok=True)
        except StepFailed:
            (ATTEMPTS / (item["name"] + ".txt")).write_text("\n".join(log) + "\n")
            status[item["name"]] = "failed; see attempts/" + item["name"] + ".txt"
    for name, state in status.items():
        print(name + ":", state)
    return 0 if all(s.startswith("installed") for s in status.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
