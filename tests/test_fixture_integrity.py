#!/usr/bin/env python3
"""Gate: single-source SHA-256 integrity verification for golden test fixtures.

Replaces hardcoded hashes duplicated across docs, rules, and CI YAML with one
manifest (`tests/fixture_checksums.sha256`). Run via pytest or directly:

    uv run python tests/test_fixture_integrity.py
"""

from __future__ import annotations

import hashlib
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
MANIFEST = pathlib.Path(__file__).resolve().parent / "fixture_checksums.sha256"
_SHA256_LINE = re.compile(r"^([0-9a-f]{64})  (.+)$")


def parse_manifest(path: pathlib.Path = MANIFEST) -> tuple[list[tuple[str, str]], list[str]]:
    """Parse `<sha256>  <repo-relative-path>` lines, ignoring blanks and `#` comments."""
    entries: list[tuple[str, str]] = []
    errors: list[str] = []
    if not path.is_file():
        return entries, [f"MISSING_MANIFEST {path}: fixture checksum manifest does not exist"]

    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SHA256_LINE.match(raw_line)
        if not match:
            errors.append(
                f"MALFORMED_LINE {path.name}:{lineno}: expected '<64-hex-sha256>  <relpath>', got {raw_line!r}"
            )
            continue
        entries.append((match.group(1), match.group(2)))
    return entries, errors


def verify_manifest(
    manifest_path: pathlib.Path = MANIFEST,
    root: pathlib.Path = ROOT,
) -> list[str]:
    """Verify every file listed in `manifest_path` matches its recorded SHA-256."""
    entries, errors = parse_manifest(manifest_path)
    if not entries and not errors:
        errors.append(f"EMPTY_MANIFEST {manifest_path}: no fixture entries recorded")
        return errors

    for expected_sha, relpath in entries:
        target = root / pathlib.PurePosixPath(relpath)
        if not target.is_file():
            errors.append(f"MISSING_FIXTURE {relpath}: listed in {manifest_path.name} but file is absent")
            continue
        data = target.read_bytes()
        actual_sha = hashlib.sha256(data).hexdigest()
        if actual_sha != expected_sha:
            crlf_note = " (contains CRLF bytes; expected LF)" if b"\r\n" in data else ""
            errors.append(f"CHECKSUM_MISMATCH {relpath}: expected {expected_sha}, got {actual_sha}{crlf_note}")
    return errors


def main() -> int:
    errors = verify_manifest()
    if errors:
        for err in errors:
            print("FAIL " + err)
        print(f"=== {len(errors)} FIXTURE INTEGRITY FAILURE(S) ===")
        return 1
    entries, _ = parse_manifest()
    print(f"=== ALL {len(entries)} FIXTURE CHECKSUM(S) VERIFIED ===")
    return 0


# --- unit tests for the integrity gate ---------------------------------------------


def test_valid_manifest_passes(tmp_path):
    fixture = tmp_path / "tests" / "fixtures" / "sample.json"
    fixture.parent.mkdir(parents=True)
    payload = b'{"ok": true}\n'
    fixture.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()

    manifest = tmp_path / "fixture_checksums.sha256"
    manifest.write_text(
        f"# Fixture manifest\n\n{digest}  tests/fixtures/sample.json\n",
        encoding="utf-8",
    )

    assert verify_manifest(manifest, root=tmp_path) == []


def test_modified_fixture_fails(tmp_path):
    fixture = tmp_path / "tests" / "fixtures" / "sample.json"
    fixture.parent.mkdir(parents=True)
    fixture.write_bytes(b'{"ok": true}\n')
    digest = hashlib.sha256(b'{"ok": false}\n').hexdigest()

    manifest = tmp_path / "fixture_checksums.sha256"
    manifest.write_text(f"{digest}  tests/fixtures/sample.json\n", encoding="utf-8")

    errors = verify_manifest(manifest, root=tmp_path)
    assert len(errors) == 1
    assert errors[0].startswith("CHECKSUM_MISMATCH tests/fixtures/sample.json")


def test_crlf_corruption_reports_crlf_hint(tmp_path):
    fixture = tmp_path / "tests" / "fixtures" / "sample.json"
    fixture.parent.mkdir(parents=True)
    lf_bytes = b'{"a": 1}\n{"b": 2}\n'
    crlf_bytes = lf_bytes.replace(b"\n", b"\r\n")
    fixture.write_bytes(crlf_bytes)

    manifest = tmp_path / "fixture_checksums.sha256"
    manifest.write_text(
        f"{hashlib.sha256(lf_bytes).hexdigest()}  tests/fixtures/sample.json\n",
        encoding="utf-8",
    )

    errors = verify_manifest(manifest, root=tmp_path)
    assert len(errors) == 1
    assert "CRLF" in errors[0]


def test_missing_fixture_fails(tmp_path):
    manifest = tmp_path / "fixture_checksums.sha256"
    manifest.write_text(f"{'0' * 64}  tests/fixtures/missing.json\n", encoding="utf-8")

    errors = verify_manifest(manifest, root=tmp_path)
    assert len(errors) == 1
    assert errors[0].startswith("MISSING_FIXTURE tests/fixtures/missing.json")


def test_malformed_manifest_line_fails(tmp_path):
    manifest = tmp_path / "fixture_checksums.sha256"
    manifest.write_text("not-a-sha256  tests/fixtures/sample.json\n", encoding="utf-8")

    errors = verify_manifest(manifest, root=tmp_path)
    assert any(err.startswith("MALFORMED_LINE") for err in errors)


def test_repo_fixture_checksums_pass():
    """The real repo gate: planner_golden.json is listed and matches its SHA-256."""
    entries, parse_errors = parse_manifest()
    assert parse_errors == []
    paths = [relpath for _, relpath in entries]
    assert "tests/fixtures/planner_golden.json" in paths
    assert verify_manifest() == []


if __name__ == "__main__":
    sys.exit(main())
