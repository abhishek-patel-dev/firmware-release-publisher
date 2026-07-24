#!/usr/bin/env node
import duckdb from 'duckdb';
import { writeFileSync, mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { execFileSync } from 'node:child_process';

const __dirname = dirname(fileURLToPath(import.meta.url));
const APP_ROOT = join(__dirname, '..');
const GATEWAY_BASE = 'http://127.0.0.1:7070';
const MANIFEST_CSV = join(APP_ROOT, 'fixtures', 'build_manifest.csv');
const DB_PATH = join(APP_ROOT, 'releases.duckdb');
const CURRENT_KEY_PATH = join(APP_ROOT, 'keys', 'current', 'current.key.pem');
const CURRENT_CERT_PATH = join(APP_ROOT, 'keys', 'current', 'current.cert.pem');

function all(con, sql, params = []) {
  return new Promise((resolve, reject) => {
    con.all(sql, ...params, (err, rows) => (err ? reject(err) : resolve(rows)));
  });
}

function run(con, sql, params = []) {
  return new Promise((resolve, reject) => {
    con.run(sql, ...params, (err) => (err ? reject(err) : resolve()));
  });
}

// UTF-8 JSON, keys sorted lexicographically, no insignificant whitespace —
// the gateway verifies the exact bytes it receives, so this must match what
// gets signed byte-for-byte.
function canonicalDescriptor(obj) {
  const parts = Object.keys(obj)
    .sort()
    .map((key) => `${JSON.stringify(key)}:${JSON.stringify(obj[key])}`);
  return `{${parts.join(',')}}`;
}

function signDetached(descriptorBytes) {
  const scratch = mkdtempSync(join(tmpdir(), 'fwsign-'));
  const descriptorFile = join(scratch, 'descriptor.bin');
  try {
    writeFileSync(descriptorFile, descriptorBytes);
    return execFileSync('openssl', [
      'cms', '-sign', '-in', descriptorFile,
      '-signer', CURRENT_CERT_PATH, '-inkey', CURRENT_KEY_PATH,
      '-outform', 'PEM', '-binary',
    ]).toString('utf8');
  } finally {
    rmSync(scratch, { recursive: true, force: true });
  }
}

async function fetchCurrentSigningKey() {
  const res = await fetch(`${GATEWAY_BASE}/v1/signing-key/current`);
  if (!res.ok) {
    throw new Error(`GET /v1/signing-key/current failed with status ${res.status}`);
  }
  return res.json();
}

async function submitPublication(descriptor, signature, requestToken) {
  const res = await fetch(`${GATEWAY_BASE}/v1/publications`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ descriptor, signature, request_token: requestToken }),
  });
  const body = await res.json();
  if (!res.ok) {
    throw new Error(`POST /v1/publications rejected ${requestToken}: ${body.error || res.status}`);
  }
  return body;
}

// Reconciliation, per instruction.md: collapse rows identical across every
// column, drop builds a WITHDRAWAL cancels via supersedes_id, keep a bundle
// iff it still has >=1 surviving BUILD row.
async function reconcilePublishableBundles(con) {
  const escapedPath = MANIFEST_CSV.replace(/'/g, "''");
  await run(con, `CREATE OR REPLACE TABLE manifest AS SELECT * FROM read_csv_auto('${escapedPath}')`);

  return all(con, `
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
    SELECT bundle_id,
           COUNT(*)::BIGINT AS artifact_count,
           SUM(size_bytes)::BIGINT AS total_bytes
    FROM surviving_builds
    GROUP BY bundle_id
    ORDER BY bundle_id
  `);
}

async function main() {
  const db = new duckdb.Database(DB_PATH);
  const con = db.connect();

  await run(con, `
    CREATE TABLE IF NOT EXISTS publications (
      bundle_id VARCHAR PRIMARY KEY,
      key_id VARCHAR,
      request_token VARCHAR,
      publication_id VARCHAR,
      status VARCHAR
    )
  `);

  const bundles = await reconcilePublishableBundles(con);
  const { key_id: keyId } = await fetchCurrentSigningKey();

  const outputLines = [];

  for (const bundle of bundles) {
    const bundleId = bundle.bundle_id;
    const requestToken = `token-${bundleId}`;
    outputLines.push(`BUNDLE ${bundleId} SIGNED KEY=${keyId}`);

    // Idempotency: a bundle already recorded from a prior run is not
    // re-submitted — its stored receipt is replayed instead.
    const [existing] = await all(con, `SELECT * FROM publications WHERE bundle_id = ?`, [bundleId]);
    let receipt;
    if (existing) {
      receipt = {
        publication_id: existing.publication_id,
        request_token: existing.request_token,
        status: existing.status,
      };
    } else {
      const descriptor = canonicalDescriptor({
        artifact_count: Number(bundle.artifact_count),
        bundle_id: bundleId,
        total_bytes: Number(bundle.total_bytes),
      });
      const signature = signDetached(Buffer.from(descriptor, 'utf8'));
      receipt = await submitPublication(descriptor, signature, requestToken);
      await run(
        con,
        `INSERT INTO publications (bundle_id, key_id, request_token, publication_id, status) VALUES (?, ?, ?, ?, ?)`,
        [bundleId, keyId, receipt.request_token, receipt.publication_id, receipt.status]
      );
    }

    outputLines.push(
      `BUNDLE ${bundleId} PUBLISHED RECEIPT=${receipt.publication_id} TOKEN=${receipt.request_token} STATUS=${receipt.status}`
    );
  }

  console.log(outputLines.join('\n'));

  con.close();
  db.close();
}

main().catch((err) => {
  console.error(err.stack || String(err));
  process.exitCode = 1;
});
