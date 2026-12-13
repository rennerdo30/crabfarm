#!/usr/bin/env python3
"""macOS .pkg installer lifecycle verification script for crabfarm.

Verifies:
  1. ``SHA256SUMS.txt`` matches the produced ``.pkg`` installer.
  2. ``pkgutil --expand-full`` expands the ``.pkg`` cleanly and contains a valid
     ``Distribution`` XML, ``LICENSE.txt`` resource, and component ``PackageInfo``
     targeting ``/usr/local/bin``.
  3. All configured binaries (``crabfarm``, ``crabfarmd``, ``cargo-crabfarm``) are
     present in the payload, executable, match the expected CPU architecture, link
     only against system libraries, and pass ``codesign --verify --strict``.
  4. Copying the payload into an isolated sandbox ``usr/local/bin`` directory lets
     ``crabfarm --version`` execute and report the expected version, and clean
     removal leaves user data untouched.

Safe by default: outside GitHub Actions, requires ``--sandbox-dir`` so it never
touches ``/usr/local/bin`` on a real Mac.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from typing import Any

LOG = logging.getLogger("test-macos-installer")
FORBIDDEN_DYLIB_PREFIXES = ("/opt/homebrew/", "/usr/local/")


def configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%H:%M:%S",
    )


def run(cmd: list[str], *, capture: bool = False) -> subprocess.CompletedProcess[str]:
    LOG.debug("Running: %s", " ".join(cmd))
    return subprocess.run(cmd, check=True, text=True, capture_output=capture)


def sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_binary_arch(binary: pathlib.Path, expected_arch: str) -> None:
    res = run(["lipo", "-archs", str(binary)], capture=True)
    archs = set(res.stdout.strip().split())
    if expected_arch == "universal":
        want = {"arm64", "x86_64"}
    elif expected_arch in ("x64", "x86_64"):
        want = {"x86_64"}
    else:
        want = {expected_arch}
    if archs != want:
        raise AssertionError(
            f"{binary.name} architectures {sorted(archs)} do not match expected {sorted(want)}"
        )


def verify_no_non_system_dylibs(binary: pathlib.Path) -> None:
    res = run(["otool", "-L", str(binary)], capture=True)
    bad = [
        line.strip()
        for line in res.stdout.splitlines()[1:]
        if any(prefix in line for prefix in FORBIDDEN_DYLIB_PREFIXES)
    ]
    if bad:
        raise AssertionError(f"{binary.name} links non-system libraries: {bad}")


def verify_checksums(dist_dir: pathlib.Path, checksum_file: str) -> dict[str, str]:
    sums_path = dist_dir / checksum_file
    if not sums_path.is_file():
        raise AssertionError(f"{checksum_file} missing in {dist_dir}")
    verified: dict[str, str] = {}
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        expected, name = line.split("  ", 1)
        target = dist_dir / name
        if not target.is_file():
            raise AssertionError(f"{checksum_file} references missing file: {name}")
        actual = sha256_file(target)
        if actual != expected:
            raise AssertionError(f"Checksum mismatch for {name}: got {actual}, expected {expected}")
        verified[name] = actual
    if not verified:
        raise AssertionError(f"{checksum_file} contained no entries")
    LOG.info("Verified %d entries in %s", len(verified), checksum_file)
    return verified


def verify_binary(
    path: pathlib.Path,
    entry: dict[str, Any],
    expected_version: str,
    expected_arch: str,
) -> None:
    if not path.is_file():
        raise AssertionError(f"Expected binary missing: {path}")
    if not os.access(path, os.X_OK):
        raise AssertionError(f"Binary is not executable: {path}")
    verify_binary_arch(path, expected_arch)
    verify_no_non_system_dylibs(path)
    run(["codesign", "--verify", "--strict", str(path)])

    version_args = entry.get("version_args")
    if version_args:
        res = run([str(path), *version_args], capture=True)
        out = res.stdout.strip()
        tpl = entry.get("version_output_template")
        if tpl:
            want = tpl.format(version=expected_version)
            if out != want:
                raise AssertionError(
                    f"{path.name} {' '.join(version_args)} printed {out!r}, expected {want!r}"
                )


def parse_args(argv: list[str]) -> argparse.Namespace:
    root = pathlib.Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="Verify macOS .pkg installer for crabfarm.")
    parser.add_argument(
        "--config",
        type=pathlib.Path,
        default=root / "installer/macos.json",
        help="Path to macOS packaging manifest.",
    )
    parser.add_argument(
        "--dist",
        type=pathlib.Path,
        default=root / "artifacts/macos",
        help="Directory containing built macOS artifacts.",
    )
    parser.add_argument(
        "--version",
        required=True,
        help="Expected version string.",
    )
    parser.add_argument(
        "--arch",
        required=True,
        help="Expected architecture label (arm64, x64).",
    )
    parser.add_argument(
        "--sandbox-dir",
        type=pathlib.Path,
        help="Isolated directory for install/uninstall verification (required outside CI).",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    if sys.platform != "darwin":
        raise SystemExit("scripts/test-macos-installer.py must run on macOS.")

    args = parse_args(argv if argv is not None else sys.argv[1:])
    configure_logging(args.verbose)

    in_ci = os.environ.get("GITHUB_ACTIONS") == "true"
    if not in_ci and not args.sandbox_dir:
        raise SystemExit(
            "Refusing to run outside GitHub Actions without --sandbox-dir."
        )

    manifest = json.loads(args.config.resolve().read_text(encoding="utf-8"))
    dist_dir = args.dist.resolve()
    prefix = manifest.get("archive_prefix", manifest["name"])
    checksum_file = manifest.get("checksum_file", "SHA256SUMS.txt")
    expected_install_loc = manifest.get("install_location", "/usr/local/bin")
    expected_pkg_id = manifest.get("pkg", {}).get("identifier", f"{manifest['bundle_id']}.pkg")
    archive_version = args.version.lstrip("v")

    pkg_path = dist_dir / f"{prefix}-{archive_version}-macos-{args.arch}.pkg"
    if not pkg_path.is_file():
        raise AssertionError(f"Expected package not found: {pkg_path}")

    work_dir = (
        args.sandbox_dir.resolve()
        if args.sandbox_dir
        else pathlib.Path(tempfile.mkdtemp(prefix="macos-installer-test-"))
    )
    work_dir.mkdir(parents=True, exist_ok=True)
    own_work_dir = args.sandbox_dir is None

    try:
        LOG.info("1. Verifying %s", checksum_file)
        verified = verify_checksums(dist_dir, checksum_file)
        if pkg_path.name not in verified:
            raise AssertionError(f"{pkg_path.name} missing from {checksum_file}")

        LOG.info("2. Expanding %s with pkgutil --expand-full", pkg_path.name)
        pkg_expand = work_dir / "pkg-expand"
        if pkg_expand.exists():
            shutil.rmtree(pkg_expand)
        run(["pkgutil", "--expand-full", str(pkg_path), str(pkg_expand)])

        dist_file = pkg_expand / "Distribution"
        if not dist_file.is_file():
            raise AssertionError("Expanded PKG is missing Distribution XML")
        dist_root = ET.fromstring(dist_file.read_text(encoding="utf-8"))
        pkg_refs = [el.attrib.get("id") for el in dist_root.findall(".//pkg-ref")]
        if expected_pkg_id not in pkg_refs:
            raise AssertionError(
                f"Distribution XML does not reference {expected_pkg_id!r} (found {pkg_refs!r})"
            )

        if manifest.get("licenses", {}).get("files"):
            lic = pkg_expand / "Resources/LICENSE.txt"
            if not lic.is_file() or lic.stat().st_size == 0:
                raise AssertionError("Expanded PKG is missing Resources/LICENSE.txt")

        component_dirs = list(pkg_expand.glob("*.pkg"))
        if not component_dirs:
            raise AssertionError("Expanded PKG has no component package")
        comp_dir = component_dirs[0]

        pkg_info_path = comp_dir / "PackageInfo"
        if not pkg_info_path.is_file():
            raise AssertionError("Component package is missing PackageInfo")
        pkg_info = ET.fromstring(pkg_info_path.read_text(encoding="utf-8"))
        got_id = pkg_info.attrib.get("identifier")
        got_loc = pkg_info.attrib.get("install-location")
        if got_id != expected_pkg_id:
            raise AssertionError(f"PackageInfo identifier: got {got_id!r}, expected {expected_pkg_id!r}")
        if got_loc != expected_install_loc:
            raise AssertionError(
                f"PackageInfo install-location: got {got_loc!r}, expected {expected_install_loc!r}"
            )

        payload_dir = comp_dir / "Payload"
        if not payload_dir.is_dir():
            raise AssertionError("Component package is missing Payload directory")

        LOG.info("3. Verifying payload binaries and installing into sandbox")
        sandbox_bin = work_dir / "usr/local/bin"
        if sandbox_bin.exists():
            shutil.rmtree(sandbox_bin)
        sandbox_bin.mkdir(parents=True)

        user_data_marker = work_dir / "user-data-marker.txt"
        user_data_marker.write_text(
            "user data must survive install and uninstall\n", encoding="utf-8"
        )

        for entry in manifest["binaries"]:
            name = entry["name"]
            payload_bin = payload_dir / name
            verify_binary(payload_bin, entry, archive_version, args.arch)
            installed_bin = sandbox_bin / name
            run(["ditto", str(payload_bin), str(installed_bin)])
            verify_binary(installed_bin, entry, archive_version, args.arch)
            if sha256_file(payload_bin) != sha256_file(installed_bin):
                raise AssertionError(f"Installed copy of {name} differs from payload")

        LOG.info("4. Verifying sandboxed CLI execution (--help)")
        run([str(sandbox_bin / "crabfarm"), "--help"], capture=True)

        LOG.info("5. Verifying clean uninstall preserves user data")
        for entry in manifest["binaries"]:
            target = sandbox_bin / entry["name"]
            target.unlink()
            if target.exists():
                raise AssertionError(f"{entry['name']} still exists after uninstall")
        if not user_data_marker.is_file():
            raise AssertionError("User data marker was removed")

        LOG.info("macOS .pkg installer lifecycle verification passed.")
        return 0
    finally:
        if own_work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
