#!/usr/bin/env python3
"""Write the hash-pinned runtime lock of one terminal target.

The terminal archive installs its Python packages from `packaging/locks/runtime-<target>-cp312.txt` with
`pip install --require-hashes --no-deps --only-binary=:all:`: every package, direct or not, is named with an exact
version and the SHA-256 of the wheel(s) accepted for it, so a build can only ever install the files this lock lists.
The lock is made here, from `requirements.txt` + `requirements-monitor.txt` (the direct, version-pinned runtime
packages) by letting pip resolve and download the wheels for the target's tags and hashing what it fetched.

    python packaging/lock_wheels.py --target windows-x86_64          # writes packaging/locks/...
    python packaging/lock_wheels.py --target linux-x86_64 --check    # fails when the committed lock differs
    python packaging/lock_wheels.py --target linux-x86_64 --download wheelhouse/   # exactly the locked wheels

Run it when a pin in requirements.txt changes, review the diff, commit. Building an archive never runs it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ROOT = REPO / "terminal"          # the Terminal's source tree: the same layout as the archive
LOCKS = REPO / "tools" / "packaging" / "locks"
INPUTS = ("requirements.txt", "requirements-monitor.txt")

#: pip's tags for each target, and the environment markers evaluate under for it.
TARGETS = {
    "windows-x86_64": {"platforms": ["win_amd64"], "env": {"sys_platform": "win32", "platform_system": "Windows",
                                                            "os_name": "nt"}},
    "linux-x86_64": {"platforms": ["manylinux2014_x86_64", "manylinux_2_17_x86_64", "manylinux_2_28_x86_64",
                                   "manylinux_2_34_x86_64", "linux_x86_64"],
                     "env": {"sys_platform": "linux", "platform_system": "Linux", "os_name": "posix"}},
    "linux-aarch64": {"platforms": ["manylinux2014_aarch64", "manylinux_2_17_aarch64", "manylinux_2_28_aarch64",
                                    "manylinux_2_34_aarch64", "linux_aarch64"],
                      "env": {"sys_platform": "linux", "platform_system": "Linux", "os_name": "posix"}},
    "darwin-arm64": {"platforms": ["macosx_11_0_arm64", "macosx_12_0_arm64", "macosx_13_0_arm64",
                                   "macosx_14_0_arm64"],
                     "env": {"sys_platform": "darwin", "platform_system": "Darwin", "os_name": "posix"}},
}
PYTHON = "3.12"
ABI = "cp312"

#: Direct pins that ship only cp39-abi3 wheels (no cp312 build): pip's cross-target tag set
#: (`--python-version 3.12 --abi cp312`) cannot see them, so they are fetched by filename from PyPI and hashed
#: here.  On the target's own Python 3.12 the same wheel installs normally from the lock.
ABI3_ONLY = {"llguidance"}

#: What a cp39-abi3 wheel's filename must contain for each target.
_PLATFORM_WORDS = {
    "windows-x86_64": ("win_amd64",),
    "linux-x86_64": ("manylinux", "x86_64"),
    "linux-aarch64": ("manylinux", "aarch64"),
    "darwin-arm64": ("macosx", "arm64"),
}


def lock_path(target: str) -> Path:
    return LOCKS / f"runtime-{target}-{ABI}.txt"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _dropped_for_target(target: str) -> set[str]:
    """Direct requirements whose environment marker is false for the target (pip evaluated markers for the host that
    runs this script: a Windows-only package must not land in the Linux lock, nor the reverse)."""
    from packaging.requirements import Requirement
    env = {"python_version": PYTHON, "python_full_version": PYTHON + ".15", "implementation_name": "cpython",
           "platform_python_implementation": "CPython", **TARGETS[target]["env"]}
    dropped = set()
    for name in INPUTS:
        for line in (ROOT / name).read_text(encoding="utf-8").splitlines():
            line = line.split(" #")[0].strip()
            if not line or line.startswith("#"):
                continue
            req = Requirement(line)
            if req.marker is not None and not req.marker.evaluate(env):
                dropped.add(norm(req.name))
    # a requirement listed twice with different markers (numpy) is kept when any line applies
    kept = set()
    for name in INPUTS:
        for line in (ROOT / name).read_text(encoding="utf-8").splitlines():
            line = line.split(" #")[0].strip()
            if not line or line.startswith("#"):
                continue
            req = Requirement(line)
            if req.marker is None or req.marker.evaluate(env):
                kept.add(norm(req.name))
    return dropped - kept


def _abi3_wheels(target: str, names: set[str], dest: Path) -> None:
    """Download the cp39-abi3 wheel of each `names` pin for `target` into `dest` (PyPI JSON API, the filename
    chosen by the target's platform words), checking the JSON API's SHA-256.  Nothing happens for a name that
    shipped a cp312 wheel: pip already fetched it."""
    versions: dict[str, str] = {}
    for fname in INPUTS:
        for line in (ROOT / fname).read_text(encoding="utf-8").splitlines():
            line = line.split(" #")[0].strip()
            m = re.match(r"^([A-Za-z0-9_.-]+)==([^\s;]+)", line)
            if m and norm(m.group(1)) in names:
                versions[norm(m.group(1))] = m.group(2)
    words = _PLATFORM_WORDS[target]
    for name, version in sorted(versions.items()):
        with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=60) as fh:
            meta = json.load(fh)
        chosen = [u for u in meta.get("urls", [])
                  if "cp39-abi3" in u["filename"] and all(w in u["filename"] for w in words)]
        if not chosen:
            raise SystemExit(f"no cp39-abi3 wheel for {name} {version} on {target}")
        for u in chosen:
            path = dest / u["filename"]
            urllib.request.urlretrieve(u["url"], path)
            digest = (u.get("digests") or {}).get("sha256")
            if digest and sha256(path) != digest:
                raise SystemExit(f"{u['filename']} does not match its PyPI SHA-256")


def build_lock(target: str) -> str:
    spec = TARGETS[target]
    with tempfile.TemporaryDirectory(prefix="strata-lock-") as tmp:
        cmd = [sys.executable, "-m", "pip", "download", "--quiet", "--only-binary=:all:",
               "--python-version", PYTHON, "--implementation", "cp", "--abi", ABI, "-d", tmp]
        for p in spec["platforms"]:
            cmd += ["--platform", p]
        for name in INPUTS:
            cmd += ["-r", str(ROOT / name)]
        subprocess.run(cmd, check=True)
        have = {norm(w.name.split("-")[0]) for w in Path(tmp).glob("*.whl")}
        _abi3_wheels(target, ABI3_ONLY - have, Path(tmp))
        wheels: dict[str, tuple[str, list[str]]] = {}
        for whl in sorted(Path(tmp).glob("*.whl")):
            name, version = whl.name.split("-")[:2]
            wheels.setdefault(norm(name), (version, []))[1].append(sha256(whl))
    drop = _dropped_for_target(target)
    out = [
        "# Hash-pinned runtime packages for the " + target + " terminal archive (CPython 3.12, " + ABI + ").",
        "# Made by packaging/lock_wheels.py from requirements.txt + requirements-monitor.txt; installed at BUILD time with",
        "#   pip install --require-hashes --no-deps --only-binary=:all: -r <this file>",
        "# and never on the user's PC. To change a package: edit requirements.txt, run lock_wheels.py, review the diff.",
    ]
    for name in sorted(wheels):
        if name in drop:
            continue
        version, hashes = wheels[name]
        out.append(f"{name}=={version} \\")
        out.append(" \\\n".join(f"    --hash=sha256:{h}" for h in sorted(set(hashes))))
    return "\n".join(out) + "\n"


def download_locked(target: str, dest: Path) -> int:
    """Fetch exactly the wheels the committed lock names (pip verifies every hash) into `dest`, for a build on a
    machine with no internet: package_terminal.py --wheelhouse dest. Works from any host for any target."""
    spec = TARGETS[target]
    dest.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-m", "pip", "download", "--quiet", "--only-binary=:all:", "--require-hashes", "--no-deps",
           "--python-version", PYTHON, "--implementation", "cp", "--abi", ABI, "-d", str(dest),
           "-r", str(lock_path(target))]
    for p in spec["platforms"]:
        cmd += ["--platform", p]
    subprocess.run(cmd, check=True)
    have = {norm(w.name.split("-")[0]) for w in dest.glob("*.whl")}
    _abi3_wheels(target, ABI3_ONLY - have, dest)
    allowed = set(re.findall(r"--hash=sha256:([0-9a-f]{64})", lock_path(target).read_text(encoding="utf-8")))
    for whl in dest.glob("*.whl"):
        if norm(whl.name.split("-")[0]) in ABI3_ONLY and sha256(whl) not in allowed:
            raise SystemExit(f"{whl.name} does not match the lock's SHA-256")
    count = len(list(dest.glob("*.whl")))
    print(f"{count} wheels in {dest}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--target", choices=sorted(TARGETS), required=True)
    ap.add_argument("--check", action="store_true", help="compare with the committed lock instead of writing")
    ap.add_argument("--download", metavar="DIR", help="fetch the locked wheels into DIR (hash-checked) and stop")
    a = ap.parse_args()
    if a.download:
        return download_locked(a.target, Path(a.download))
    text = build_lock(a.target)
    path = lock_path(a.target)
    if a.check:
        same = path.exists() and path.read_text(encoding="utf-8") == text
        print(("lock is current: " if same else "lock DIFFERS: ") + str(path))
        return 0 if same else 1
    LOCKS.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {path} ({text.count('==')} packages)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
