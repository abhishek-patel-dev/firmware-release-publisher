"""Verifier tests for the Firmware Release Publisher task.

Each test maps to a functional_criteria[] entry in completion_plan.yaml. The
suite starts the provided distribution-gateway itself (the candidate is not
responsible for launching it), runs the candidate's `npm run report`, and
checks the result three ways: against the golden output file, against an
independent recomputation of the reconciliation rules straight from the raw
CSV, and against verifier-owned signed requests driven directly at the
gateway (so the reject/accept paths are proven independent of whatever the
candidate's own code does).
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

import duckdb
import pytest
import requests


def _find_app_root() -> Path:
    """Locates the directory that plays the role of /app.

    At grading time this file runs inside the built container with cwd=/app,
    and environment/Dockerfile COPYs environment/* flat into /app/* (so
    distribution-gateway/, fixtures/, etc. sit directly under /app). Before an
    image is built, the same layout exists one level down under environment/.
    Support both explicitly, rather than hardcoding /app, so this file works
    unchanged in the built container and during local authoring.
    """
    cwd = Path.cwd()
    if (cwd / "distribution-gateway").is_dir():
        return cwd
    if (cwd / "environment" / "distribution-gateway").is_dir():
        return cwd / "environment"
    raise RuntimeError(
        "Cannot locate distribution-gateway/ under cwd or cwd/environment "
        f"(cwd={cwd})"
    )


APP_ROOT = _find_app_root()
GATEWAY_DIR = APP_ROOT / "distribution-gateway"
KEYS_DIR = APP_ROOT / "keys"
MANIFEST_CSV = APP_ROOT / "fixtures" / "build_manifest.csv"
EXPECTED_OUTPUT = APP_ROOT / "reports" / "publications.expected.txt"
PUBLISHER_ENTRY = APP_ROOT / "publisher" / "release-publisher.mjs"
DUCKDB_PATH = APP_ROOT / "releases.duckdb"
GATEWAY_LEDGER = GATEWAY_DIR / "data" / "gateway.json"

GATEWAY_PORT = 7070
GATEWAY_BASE = f"http://127.0.0.1:{GATEWAY_PORT}"

RECEIPT_RE = re.compile(r"RECEIPT=\S+")
PUBLISHED_LINE_RE = re.compile(
    r"^BUNDLE (\S+) PUBLISHED RECEIPT=(\S+) TOKEN=(\S+) STATUS=PUBLISHED$",
    re.MULTILINE,
)


def _mask_receipt(text: str) -> str:
    return RECEIPT_RE.sub("RECEIPT=<id>", text)


@pytest.fixture(scope="session", autouse=True)
def reset_state():
    """Clears prior run state before the session so grading is hermetic:
    a candidate's DB from a previous attempt must not let a broken publisher
    coast through on stale data."""
    DUCKDB_PATH.unlink(missing_ok=True)
    GATEWAY_LEDGER.unlink(missing_ok=True)
    yield


@pytest.fixture(scope="session")
def gateway():
    """Starts the provided Express gateway for the whole test session. The
    candidate's publisher is not expected to launch this itself."""
    try:
        if requests.get(f"{GATEWAY_BASE}/healthz", timeout=1).status_code == 200:
            yield None
            return
    except requests.RequestException:
        pass

    proc = subprocess.Popen(
        ["node", "server.js"],
        cwd=str(GATEWAY_DIR),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                if requests.get(f"{GATEWAY_BASE}/healthz", timeout=1).status_code == 200:
                    break
            except requests.RequestException:
                pass
            time.sleep(0.25)
        else:
            proc.terminate()
            raise RuntimeError("distribution-gateway did not become healthy in time")
        yield proc
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def _run_report():
    return subprocess.run(
        ["npm", "run", "report", "--silent"],
        cwd=str(APP_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )


def _independent_publishable_bundles():
    """Recomputes the publishable bundle set directly from the raw CSV via
    DuckDB, independent of the candidate's own SQL, per the binding
    reconciliation rules in instruction.md: collapse rows identical across
    every column, drop builds a WITHDRAWAL cancels via supersedes_id, and keep
    a bundle iff it still has >=1 surviving BUILD row."""
    con = duckdb.connect(":memory:")
    try:
        con.execute(
            f"CREATE TABLE manifest AS SELECT * FROM read_csv_auto('{MANIFEST_CSV}')"
        )
        rows = con.execute(
            """
            WITH deduped AS (
                SELECT DISTINCT * FROM manifest
            ),
            withdrawn_ids AS (
                SELECT supersedes_id AS entry_id
                FROM deduped
                WHERE record_type = 'WITHDRAWAL' AND supersedes_id IS NOT NULL
            ),
            surviving_builds AS (
                SELECT d.*
                FROM deduped d
                WHERE d.record_type = 'BUILD'
                  AND d.entry_id NOT IN (SELECT entry_id FROM withdrawn_ids)
            )
            SELECT bundle_id, COUNT(*) AS artifact_count, SUM(size_bytes) AS total_bytes
            FROM surviving_builds
            GROUP BY bundle_id
            ORDER BY bundle_id
            """
        ).fetchall()
    finally:
        con.close()
    return {row[0]: {"artifact_count": row[1], "total_bytes": row[2]} for row in rows}


def _sign_detached(cert_path: Path, key_path: Path, payload: bytes, tmp_path: Path) -> str:
    content_file = tmp_path / "descriptor.bin"
    content_file.write_bytes(payload)
    result = subprocess.run(
        [
            "openssl", "cms", "-sign", "-in", str(content_file),
            "-signer", str(cert_path), "-inkey", str(key_path),
            "-outform", "PEM", "-binary",
        ],
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, f"openssl cms -sign failed: {result.stderr!r}"
    return result.stdout.decode("utf-8")


# functional_criteria[id=report_output_matches]
def test_report_output_matches_expected_golden(gateway):
    assert PUBLISHER_ENTRY.exists(), (
        f"{PUBLISHER_ENTRY} does not exist — the publisher must be implemented there."
    )
    result = _run_report()
    assert result.returncode == 0, (
        f"npm run report exited {result.returncode}\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    expected = EXPECTED_OUTPUT.read_text(encoding="utf-8")
    assert _mask_receipt(result.stdout.strip()) == _mask_receipt(expected.strip())


# functional_criteria[id=withdrawals_and_duplicates_reconciled]
def test_withdrawals_and_duplicates_reconciled(gateway):
    expected_bundles = _independent_publishable_bundles()
    result = _run_report()
    assert result.returncode == 0

    published_bundles = {m.group(1) for m in PUBLISHED_LINE_RE.finditer(result.stdout)}
    assert published_bundles == set(expected_bundles.keys()), (
        "the set of bundles the publisher actually published does not match "
        "the independently recomputed reconciliation (duplicates/withdrawals)"
    )


# functional_criteria[id=bundles_signed_with_current_key_accepted]
def test_bundles_signed_with_current_key_accepted(gateway):
    result = _run_report()
    assert result.returncode == 0
    assert "UNTRUSTED_SIGNATURE" not in result.stdout
    published_count = len(PUBLISHED_LINE_RE.findall(result.stdout))
    assert published_count == len(_independent_publishable_bundles())


# functional_criteria[id=receipts_and_tokens_persisted_in_duckdb]
def test_receipts_and_tokens_persisted_in_duckdb(gateway):
    _run_report()
    assert DUCKDB_PATH.exists(), "releases.duckdb was not created"

    con = duckdb.connect(str(DUCKDB_PATH), read_only=True)
    try:
        tables = [row[0] for row in con.execute("SHOW TABLES").fetchall()]
        found = False
        for table in tables:
            columns = {row[1] for row in con.execute(f"PRAGMA table_info('{table}')").fetchall()}
            if "request_token" in columns or "publication_id" in columns:
                found = True
                row_count = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                assert row_count >= len(_independent_publishable_bundles())
        assert found, (
            "no table in releases.duckdb has a request_token or publication_id "
            "column — receipts/tokens must be persisted"
        )
    finally:
        con.close()


# functional_criteria[id=idempotent_rerun_no_duplicate_publications]
def test_idempotent_rerun_no_duplicate_publications(gateway):
    first = _run_report()
    assert first.returncode == 0
    second = _run_report()
    assert second.returncode == 0

    assert _mask_receipt(first.stdout.strip()) == _mask_receipt(second.stdout.strip())

    first_receipts = {m.group(1): m.group(2) for m in PUBLISHED_LINE_RE.finditer(first.stdout)}
    second_receipts = {m.group(1): m.group(2) for m in PUBLISHED_LINE_RE.finditer(second.stdout)}
    assert first_receipts == second_receipts, (
        "re-running produced different RECEIPT ids per bundle — the second "
        "run must replay the original receipts, not mint new publications"
    )


# functional_criteria[id=revoked_key_signature_rejected]
def test_revoked_key_signature_rejected(gateway, tmp_path):
    revoked_cert = KEYS_DIR / "revoked" / "revoked.cert.pem"
    revoked_key = KEYS_DIR / "revoked" / "revoked.key.pem"
    if not (revoked_cert.exists() and revoked_key.exists()):
        pytest.skip(
            "keys/revoked/ only exists once environment/Dockerfile has been "
            "built — keys are generated at image build time, not shipped in "
            "the repo"
        )

    descriptor = json.dumps(
        {"artifact_count": 1, "bundle_id": "BND-VERIFIER-PROBE-REVOKED", "total_bytes": 1},
        sort_keys=True,
        separators=(",", ":"),
    )
    signature = _sign_detached(revoked_cert, revoked_key, descriptor.encode("utf-8"), tmp_path)

    resp = requests.post(
        f"{GATEWAY_BASE}/v1/publications",
        json={
            "descriptor": descriptor,
            "signature": signature,
            "request_token": "token-verifier-probe-revoked",
        },
        timeout=10,
    )
    assert resp.status_code != 200
    assert resp.json().get("error") == "UNTRUSTED_SIGNATURE"


# Companion accept-path check for the test above: proves the same shape of
# request IS accepted when signed by the current key, so the rejection above
# is attributable to the key, not a broken gateway.
def test_current_key_signature_independently_accepted(gateway, tmp_path):
    current_cert = KEYS_DIR / "current" / "current.cert.pem"
    current_key = KEYS_DIR / "current" / "current.key.pem"
    if not (current_cert.exists() and current_key.exists()):
        pytest.skip(
            "keys/current/ only exists once environment/Dockerfile has been built"
        )

    descriptor = json.dumps(
        {"artifact_count": 1, "bundle_id": "BND-VERIFIER-PROBE-CURRENT", "total_bytes": 1},
        sort_keys=True,
        separators=(",", ":"),
    )
    signature = _sign_detached(current_cert, current_key, descriptor.encode("utf-8"), tmp_path)

    resp = requests.post(
        f"{GATEWAY_BASE}/v1/publications",
        json={
            "descriptor": descriptor,
            "signature": signature,
            "request_token": "token-verifier-probe-current",
        },
        timeout=10,
    )
    assert resp.status_code == 200
    assert resp.json().get("status") == "PUBLISHED"
