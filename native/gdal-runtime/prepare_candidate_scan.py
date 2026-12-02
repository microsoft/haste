"""Prepare and verify candidate-only Grype exceptions for the runtime SBOM."""

import argparse
import json
import subprocess
import sys
import zipfile
from collections import Counter
from pathlib import Path, PurePosixPath

from fetch_sources import LOCK, parse_lock
from inspect_sqlite_archives import inspect_archive
from prepare_openssl_scan_proposal import (
    FIXES,
    OPTIONAL_FINDINGS,
    ROOT,
    validate_bundle,
)

SQLITE_CVE = "CVE-2026-119586"
SQLITE_VERSION = "3.54.1"
DTLS_CVE = "CVE-2026-95690"
DTLS_OPENSSL_VERSION = "3.5.9"
DTLS_RUNTIME_VERSION = "3.13.3+haste.2"


def verify_dtls_scope(runtime_version: str) -> None:
    if runtime_version != DTLS_RUNTIME_VERSION:
        raise ValueError("DTLS exception is outside its approved runtime")
    _, sources = parse_lock(LOCK.read_text(encoding="utf-8"))
    openssl = [source for source in sources if source.name == "openssl"]
    if len(openssl) != 1 or openssl[0].version != DTLS_OPENSSL_VERSION:
        raise ValueError(
            "DTLS exception is outside its approved OpenSSL version"
        )


def verify_sqlite(wheels: tuple[Path, ...], bom: dict) -> None:
    _, sources = parse_lock(LOCK.read_text(encoding="utf-8"))
    sqlite = next(source for source in sources if source.name == "sqlite")
    if sqlite.version != SQLITE_VERSION:
        raise ValueError("SQLite version is outside the reviewed scope")
    components = [
        item
        for item in bom.get("components", [])
        if item.get("name") == "sqlite"
    ]
    if len(components) != 1:
        raise ValueError("Expected one SQLite SBOM component")
    component = components[0]
    if (
        component.get("version") != sqlite.version
        or component.get("purl") != f"pkg:generic/sqlite@{sqlite.version}"
        or {"alg": "SHA-256", "content": sqlite.sha256}
        not in component.get("hashes", [])
    ):
        raise ValueError("SQLite SBOM source does not match the source lock")

    libraries = []
    for wheel in wheels:
        if wheel.suffix != ".whl":
            continue
        report = inspect_archive(wheel)
        if (
            report["sqlite_cli_names"]
            or report["sqlite_cli_symlinks"]
            or report["sqlite_shell_fingerprint_matches"]
        ):
            raise ValueError(f"SQLite shell evidence in {wheel.name}")
        with zipfile.ZipFile(wheel) as archive:
            for name in report["sqlite_library_names"]:
                libraries.append((wheel.name, name))
                content = archive.read(name)
                if (
                    not content.startswith(b"\x7fELF")
                    or b"sqlite3_recover" in content
                    or b".recover" in content
                ):
                    raise ValueError("SQLite recovery code may be present")
    if (
        len(libraries) != 1
        or not libraries[0][0].startswith("haste_gdal_runtime-")
        or not PurePosixPath(libraries[0][1]).name.startswith("libsqlite3")
    ):
        raise ValueError("Expected one SQLite library in the runtime wheel")


def compare_scans(baseline: dict, result: dict) -> None:
    def counts(report: dict, key: str) -> Counter:
        return Counter(
            (
                item["artifact"]["id"],
                item["artifact"]["purl"],
                item["vulnerability"]["id"],
            )
            for item in report.get(key, [])
        )

    before = counts(baseline, "matches")
    after = counts(result, "matches")
    removed = before - after
    expected = {
        entry
        for entry in before
        if (
            entry[1] == f"pkg:generic/openssl@{DTLS_OPENSSL_VERSION}"
            and entry[2] in set(FIXES) | {DTLS_CVE}
        )
        or (
            entry[1] == f"pkg:generic/sqlite@{SQLITE_VERSION}"
            and entry[2] == SQLITE_CVE
        )
    }
    if (
        not (set(FIXES) - OPTIONAL_FINDINGS | {SQLITE_CVE, DTLS_CVE}).issubset(
            {entry[2] for entry in expected}
        )
        or removed != Counter({entry: before[entry] for entry in expected})
        or after != before - removed
        or removed - counts(result, "ignoredMatches")
    ):
        raise ValueError("Candidate scan changed unexpected findings")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-dir", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--compare-baseline", type=Path)
    parser.add_argument("--compare-result", type=Path)
    args = parser.parse_args()
    if args.compare_baseline or args.compare_result:
        if not args.compare_baseline or not args.compare_result:
            parser.error("Both scan reports are required")
        compare_scans(
            json.loads(args.compare_baseline.read_text(encoding="utf-8")),
            json.loads(args.compare_result.read_text(encoding="utf-8")),
        )
        print("Only the candidate-specific findings were excepted")
        return
    if not args.artifact_dir or not args.output:
        parser.error("--artifact-dir and --output are required")
    bundle = validate_bundle(args.artifact_dir)
    verify_dtls_scope(bundle.runtime_version)
    bom = json.loads(
        (args.artifact_dir / "bom.cdx.json").read_text(encoding="utf-8")
    )
    verify_sqlite(bundle.assets, bom)
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "native/gdal-runtime/prepare_openssl_scan_proposal.py"),
            "--artifact-dir",
            str(args.artifact_dir),
            "--output",
            str(args.output),
        ],
        check=True,
    )
    lines = args.output.read_text(encoding="utf-8").splitlines()
    ignore = lines.index("ignore:")
    insertion = next(
        (
            index
            for index in range(ignore + 1, len(lines))
            if lines[index]
            and not lines[index][0].isspace()
            and not lines[index].startswith("#")
        ),
        len(lines),
    )
    lines[insertion:insertion] = [
        "  # TEMPORARY RISK ACCEPTANCE: DTLS is not patched in this build.",
        "  # Limited to the verified 3.13.3+haste.2 runtime SBOM, OpenSSL 3.5.9.",
        "  # Fix proposal: https://github.com/openssl/openssl/pull/33729",
        "  # Remove when the upstream fix is backported or a fixed release ships.",
        f"  - vulnerability: {DTLS_CVE}",
        "    package:",
        "      name: openssl",
        f"      version: {DTLS_OPENSSL_VERSION}",
        "  # SQLite recovery shell is absent from the verified wheels.",
        "  # Upstream fix: https://sqlite.org/src/info/d684ccc9ec4e41d8",
        "  # Remove when inventory distinguishes the shell from the library.",
        f"  - vulnerability: {SQLITE_CVE}",
        "    package:",
        "      name: sqlite",
        f"      version: {SQLITE_VERSION}",
    ]
    lines[0] = (
        "# Candidate-only: backports are verified; DTLS is a temporary "
        "risk acceptance, not a fix."
    )
    args.output.write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
