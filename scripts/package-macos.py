#!/usr/bin/env python3
"""Manifest-driven macOS .pkg installer builder for crabfarm CLI/daemon binaries.

Reads ``installer/macos.json`` and builds:
  - ``crabfarm-<version>-macos-<arch>.pkg`` (installs ``crabfarm``, ``crabfarmd``,
    and ``cargo-crabfarm`` into ``/usr/local/bin``)
  - ``SHA256SUMS.txt`` over produced archive artifacts

Supports optional Developer ID Application signing for binaries, optional
Developer ID Installer signing for the ``.pkg``, and optional Apple notarization
+ stapling (falling back to ad-hoc binary signing and an unsigned ``.pkg`` when
signing secrets are not configured).

Uses only Python 3 stdlib and built-in macOS tools.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import pathlib
import platform
import shutil
import subprocess
import sys
import tempfile
from typing import Any
from xml.sax.saxutils import escape as xml_escape

LOG = logging.getLogger("package-macos")
FORBIDDEN_DYLIB_PREFIXES = ("/opt/homebrew/", "/usr/local/")


def configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%H:%M:%S",
    )


def run(
    cmd: list[str],
    *,
    cwd: pathlib.Path | None = None,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    LOG.debug("Running: %s", " ".join(cmd))
    return subprocess.run(
        cmd,
        cwd=cwd,
        check=True,
        text=True,
        capture_output=capture,
    )


def detect_arch() -> str:
    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        return "arm64"
    if machine in ("x86_64", "amd64"):
        return "x64"
    return machine


def load_manifest(path: pathlib.Path) -> dict[str, Any]:
    if not path.is_file():
        raise SystemExit(f"Manifest not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    for key in ("name", "bundle_id", "binaries"):
        if not data.get(key):
            raise SystemExit(f"Manifest {path} is missing required key: {key}")
    return data


def cargo_metadata(root: pathlib.Path) -> dict[str, Any]:
    out = subprocess.check_output(
        ["cargo", "metadata", "--no-deps", "--format-version", "1"],
        cwd=root,
        text=True,
    )
    return json.loads(out)


def resolve_bin_dir_and_version(
    root: pathlib.Path,
    manifest: dict[str, Any],
    args: argparse.Namespace,
) -> tuple[pathlib.Path, str]:
    meta: dict[str, Any] | None = None
    version = args.version or manifest.get("version")

    if args.bin_dir:
        bin_dir = args.bin_dir.resolve()
        if not bin_dir.is_dir():
            raise SystemExit(f"Binary directory not found: {bin_dir}")
    else:
        build_cmd = ["cargo", "build", "--release", "--locked"]
        if args.cargo_target:
            build_cmd.extend(["--target", args.cargo_target])
        LOG.info("Building release binaries with cargo...")
        run(build_cmd, cwd=root)
        meta = cargo_metadata(root)
        target_dir = pathlib.Path(meta["target_directory"])
        if args.cargo_target:
            bin_dir = target_dir / args.cargo_target / "release"
        else:
            bin_dir = target_dir / "release"
        if not bin_dir.is_dir():
            raise SystemExit(f"Built binary directory not found: {bin_dir}")

    if not version:
        pkg = manifest.get("cargo_package", manifest["name"])
        if meta is None:
            meta = cargo_metadata(root)
        for p in meta["packages"]:
            if p["name"] == pkg:
                version = p["version"]
                break
        if not version:
            raise SystemExit("Could not determine version; pass --version or set cargo_package.")

    return bin_dir, version


def verify_no_non_system_dylibs(binary: pathlib.Path) -> None:
    linked = subprocess.check_output(["otool", "-L", str(binary)], text=True)
    bad = [
        line.strip()
        for line in linked.splitlines()[1:]
        if any(prefix in line for prefix in FORBIDDEN_DYLIB_PREFIXES)
    ]
    if bad:
        joined = "\n  ".join(bad)
        raise SystemExit(
            f"{binary.name} links against non-system libraries and is not self-contained:\n  {joined}"
        )


def codesign(target: pathlib.Path, identity: str) -> None:
    cmd = ["codesign", "--force", "--sign", identity]
    if identity != "-":
        cmd.extend(["--options", "runtime", "--timestamp"])
    cmd.append(str(target))
    run(cmd)


def prepare_license(
    root: pathlib.Path,
    manifest: dict[str, Any],
    work_dir: pathlib.Path,
) -> pathlib.Path | None:
    lic_cfg = manifest.get("licenses")
    if not lic_cfg:
        return None
    parts: list[str] = []
    if lic_cfg.get("intro"):
        parts.append(lic_cfg["intro"])
    sep = "\n" + ("=" * 80) + "\n"
    for rel in lic_cfg.get("files", []):
        src = (root / rel).resolve()
        if not src.is_file():
            raise SystemExit(f"License file not found: {src}")
        parts.append(src.read_text(encoding="utf-8").strip())
    if not parts:
        return None
    out = work_dir / "LICENSE.txt"
    out.write_text(sep.join(parts) + "\n", encoding="utf-8")
    return out


def create_pkg(
    bin_dir: pathlib.Path,
    pkg_path: pathlib.Path,
    *,
    manifest: dict[str, Any],
    version: str,
    pkg_version: str,
    license_file: pathlib.Path | None,
    sign_identity: str,
    installer_identity: str | None,
    work_dir: pathlib.Path,
) -> None:
    if pkg_path.exists():
        pkg_path.unlink()

    pkg_cfg = manifest.get("pkg", {})
    pkg_id = pkg_cfg.get("identifier", f"{manifest['bundle_id']}.pkg")
    install_loc = manifest.get("install_location", "/usr/local/bin")
    allow_user = bool(pkg_cfg.get("allow_current_user_home", False))
    allow_system = bool(pkg_cfg.get("allow_local_system", True))

    pkg_root = work_dir / "pkg-root"
    if pkg_root.exists():
        shutil.rmtree(pkg_root)
    pkg_root.mkdir(parents=True)

    for entry in manifest["binaries"]:
        bin_name = entry["name"]
        src = bin_dir / bin_name
        if not src.is_file():
            raise SystemExit(f"Required binary not found: {src}")
        dst = pkg_root / bin_name
        shutil.copy2(src, dst)
        dst.chmod(0o755)
        verify_no_non_system_dylibs(dst)
        codesign(dst, sign_identity)
        run(["codesign", "--verify", "--strict", str(dst)])
        LOG.info("Staged and signed %s", bin_name)

    archive_prefix = manifest.get("archive_prefix", manifest["name"])
    component_pkg = work_dir / f"{archive_prefix}-component.pkg"
    LOG.info("Building component pkg (%s -> %s)...", pkg_id, install_loc)
    run(
        [
            "pkgbuild",
            "--root",
            str(pkg_root),
            "--identifier",
            pkg_id,
            "--version",
            pkg_version,
            "--install-location",
            install_loc,
            str(component_pkg),
        ]
    )

    pkg_resources = work_dir / "pkg-resources"
    pkg_resources.mkdir(exist_ok=True)
    license_tag = ""
    if license_file and license_file.is_file():
        shutil.copy2(license_file, pkg_resources / "LICENSE.txt")
        license_tag = '    <license file="LICENSE.txt" mime-type="text/plain"/>\n'

    display_name = xml_escape(manifest.get("display_name", manifest["name"]))
    dist_xml = work_dir / "distribution.xml"
    dist_xml.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<installer-gui-script minSpecVersion="2">\n'
        f"    <title>{display_name} {xml_escape(version)}</title>\n"
        f"{license_tag}"
        '    <options customize="never" require-scripts="false" hostArchitectures="arm64,x86_64"/>\n'
        f'    <domains enable_anywhere="false" enable_currentUserHome="{str(allow_user).lower()}" '
        f'enable_localSystem="{str(allow_system).lower()}"/>\n'
        '    <choices-outline>\n'
        '        <line choice="default">\n'
        '            <line choice="cli"/>\n'
        '        </line>\n'
        '    </choices-outline>\n'
        '    <choice id="default"/>\n'
        '    <choice id="cli" visible="false">\n'
        f'        <pkg-ref id="{xml_escape(pkg_id)}"/>\n'
        '    </choice>\n'
        f'    <pkg-ref id="{xml_escape(pkg_id)}" version="{xml_escape(pkg_version)}" '
        f'onConclusion="none">{xml_escape(component_pkg.name)}</pkg-ref>\n'
        '</installer-gui-script>\n',
        encoding="utf-8",
    )

    cmd = [
        "productbuild",
        "--distribution",
        str(dist_xml),
        "--package-path",
        str(work_dir),
        "--resources",
        str(pkg_resources),
    ]
    if installer_identity:
        cmd.extend(["--sign", installer_identity, "--timestamp"])
    cmd.append(str(pkg_path))
    LOG.info("Building product installer %s...", pkg_path.name)
    run(cmd)


def notarize_and_staple(
    target: pathlib.Path,
    *,
    apple_id: str | None,
    team_id: str | None,
    app_password: str | None,
    keychain_profile: str | None,
) -> None:
    cmd = ["xcrun", "notarytool", "submit", str(target), "--wait"]
    if keychain_profile:
        cmd.extend(["--keychain-profile", keychain_profile])
    elif apple_id and team_id and app_password:
        cmd.extend(
            [
                "--apple-id",
                apple_id,
                "--team-id",
                team_id,
                "--password",
                app_password,
            ]
        )
    else:
        raise SystemExit(
            "--notarize requires either --notary-profile or APPLE_ID, APPLE_TEAM_ID and APPLE_APP_PASSWORD."
        )
    LOG.info("Submitting %s for Apple notarization...", target.name)
    run(cmd)
    LOG.info("Stapling notarization ticket to %s...", target.name)
    run(["xcrun", "stapler", "staple", str(target)])


def sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_args(argv: list[str]) -> argparse.Namespace:
    root = pathlib.Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(
        description="Build macOS .pkg installer for crabfarm CLI/daemon binaries."
    )
    parser.add_argument(
        "--config",
        type=pathlib.Path,
        default=root / "installer/macos.json",
        help="Path to packaging manifest JSON (default: installer/macos.json).",
    )
    parser.add_argument(
        "--bin-dir",
        type=pathlib.Path,
        help="Directory containing prebuilt binaries (skips cargo build).",
    )
    parser.add_argument(
        "--cargo-target",
        help="Optional Rust target triple for cargo build.",
    )
    parser.add_argument(
        "--version",
        help="Override package version (auto-detected from Cargo metadata if omitted).",
    )
    parser.add_argument(
        "--arch",
        help="Architecture label for archive name: arm64, x64 (default: auto).",
    )
    parser.add_argument(
        "--output",
        type=pathlib.Path,
        default=root / "artifacts/macos",
        help="Output directory for .pkg and checksums (default: artifacts/macos).",
    )
    parser.add_argument(
        "--sign-identity",
        default=os.environ.get("MACOS_SIGN_IDENTITY", "-"),
        help="codesign identity for binaries (default: $MACOS_SIGN_IDENTITY or '-' for ad-hoc).",
    )
    parser.add_argument(
        "--installer-sign-identity",
        default=os.environ.get("MACOS_INSTALLER_SIGN_IDENTITY") or None,
        help="productbuild signing identity for .pkg (default: $MACOS_INSTALLER_SIGN_IDENTITY).",
    )
    parser.add_argument(
        "--notarize",
        action="store_true",
        help="Notarize and staple the signed .pkg with xcrun notarytool.",
    )
    parser.add_argument(
        "--notary-profile",
        default=os.environ.get("APPLE_NOTARY_PROFILE") or None,
        help="Keychain profile name for notarytool (alternative to APPLE_ID env vars).",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    if sys.platform != "darwin":
        raise SystemExit("scripts/package-macos.py must be run on macOS.")

    args = parse_args(argv if argv is not None else sys.argv[1:])
    configure_logging(args.verbose)

    config_path = args.config.resolve()
    root = pathlib.Path(__file__).resolve().parents[1]
    manifest = load_manifest(config_path)

    arch = args.arch or detect_arch()
    bin_dir, version = resolve_bin_dir_and_version(root, manifest, args)
    archive_version = version.lstrip("v")
    pkg_version = archive_version.split("-", 1)[0]

    out_dir = args.output.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    archive_prefix = manifest.get("archive_prefix", manifest["name"])
    checksum_file = manifest.get("checksum_file", "SHA256SUMS.txt")
    sign_identity = args.sign_identity.strip() or "-"
    installer_identity = args.installer_sign_identity.strip() if args.installer_sign_identity else None

    if args.notarize and not installer_identity:
        raise SystemExit("--notarize requires --installer-sign-identity (Developer ID Installer).")

    pkg_path = out_dir / f"{archive_prefix}-{archive_version}-macos-{arch}.pkg"
    work_dir = pathlib.Path(tempfile.mkdtemp(prefix="package-macos-work-"))
    try:
        license_file = prepare_license(root, manifest, work_dir)
        create_pkg(
            bin_dir,
            pkg_path,
            manifest=manifest,
            version=archive_version,
            pkg_version=pkg_version,
            license_file=license_file,
            sign_identity=sign_identity,
            installer_identity=installer_identity,
            work_dir=work_dir,
        )
        if args.notarize:
            notarize_and_staple(
                pkg_path,
                apple_id=os.environ.get("APPLE_ID"),
                team_id=os.environ.get("APPLE_TEAM_ID"),
                app_password=os.environ.get("APPLE_APP_PASSWORD"),
                keychain_profile=args.notary_profile,
            )

        digest = sha256_file(pkg_path)
        LOG.info("%12d bytes  %s", pkg_path.stat().st_size, pkg_path.name)
        sums_path = out_dir / checksum_file
        sums_path.write_text(f"{digest}  {pkg_path.name}\n", encoding="utf-8")
        LOG.info("Wrote %s", sums_path)

        print(pkg_path)
        return 0
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
