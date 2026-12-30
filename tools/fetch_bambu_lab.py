#!/usr/bin/env python3
"""Put the tested release of the Bambu Lab integration into tests/vendor.

    python tools/fetch_bambu_lab.py                    # download the pinned commit from GitHub
    python tools/fetch_bambu_lab.py --from <folder>    # copy a local custom_components/bambu_lab

The files must match the hash below, whatever the source. Pictures of the frontend are left out.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path
import shutil
import tarfile
import urllib.request

VERSION = "3.0.2"
COMMIT = "596555141453a94cd109e6bc1d9bbde70e462fe8"  # tag v3.0.2
SHA256 = "77808ac89d0e959801cb4f14a2cfc3362bafdd5406a6a07e3c2f7c5be36af4f6"
URL = f"https://codeload.github.com/greghesp/ha-bambulab/tar.gz/{COMMIT}"
PREFIX = f"ha-bambulab-{COMMIT}/custom_components/bambu_lab/"
TARGET = Path(__file__).parents[1] / "tests" / "vendor" / "custom_components" / "bambu_lab"


def wanted(name: str) -> bool:
    """Return True for the files that are kept."""
    return not name.startswith("frontend/images/") and "__pycache__" not in name


def from_folder(folder: Path) -> dict[str, bytes]:
    """Read a local copy."""
    files = {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file()
    }
    return {name: data for name, data in files.items() if wanted(name)}


def from_github() -> dict[str, bytes]:
    """Download the pinned commit."""
    with urllib.request.urlopen(URL, timeout=60) as answer:
        archive = tarfile.open(fileobj=io.BytesIO(answer.read()))
    files = {
        member.name.removeprefix(PREFIX): archive.extractfile(member).read()
        for member in archive
        if member.isfile() and member.name.startswith(PREFIX)
    }
    return {name: data for name, data in files.items() if wanted(name)}


def fingerprint(files: dict[str, bytes]) -> str:
    """Return one hash over the names and contents of all files."""
    total = hashlib.sha256()
    for name in sorted(files):
        total.update(f"{hashlib.sha256(files[name]).hexdigest()}  {name}\n".encode())
    return total.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from", dest="folder", type=Path)
    folder = parser.parse_args().folder
    files = from_folder(folder) if folder else from_github()
    if (found := fingerprint(files)) != SHA256:
        raise SystemExit(f"These are not the files of version {VERSION}: {found}")
    # The release workflow writes the version into the manifest; the repository holds 0.0.0.
    manifest = json.loads(files["manifest.json"])
    manifest["version"] = VERSION
    files["manifest.json"] = json.dumps(manifest, indent=2).encode()
    shutil.rmtree(TARGET, ignore_errors=True)
    for name, data in files.items():
        path = TARGET / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    print(f"bambu_lab {VERSION}: {len(files)} files in {TARGET}")


if __name__ == "__main__":
    main()
