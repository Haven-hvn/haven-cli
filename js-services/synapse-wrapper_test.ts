/**
 * Tests for the Synapse SDK wrapper
 */
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import process from 'node:process';
import test from 'node:test';
import { supportsStreamingFetchBody } from '@filoz/synapse-core/utils';
import { CID } from 'multiformats/cid';
import {
  buildStorageFundingOptions,
  createSynapseWrapper,
  DEFAULT_STORAGE_RUNWAY_DAYS,
  filecoinWithCdnEnabled,
  formatBytes,
  isValidCid,
  probeRangeCapability,
  resolveReuseDataSetId,
  resolveReuseDataSetIds,
  parseProviderIds,
  partitionProviders,
  mergeUploadResults,
  serializeFailedAttempts,
  synapseCopies,
  synapseExcludeProviderIds,
  synapseMinCopies,
  synapseProviderIds,
} from './synapse-wrapper.ts';

test('supportsStreamingFetchBody returns true on Node.js and streams before source closes (#1218)', async () => {
  assert.equal(supportsStreamingFetchBody(), true);

  // Loopback PUT regression check: verify fetch streams the first chunk over the
  // wire before the ReadableStream closes (no pre-upload Blob buffering).
  let releaseSecondChunk!: () => void;
  const secondChunkGate = new Promise<void>((resolve) => {
    releaseSecondChunk = resolve;
  });

  const server = createServer((req, res) => {
    let bytesSeen = 0;
    req.on('data', (chunk: Buffer) => {
      bytesSeen += chunk.length;
      if (bytesSeen >= 4) {
        // Unblock the producer only after the server has actually received bytes.
        releaseSecondChunk();
      }
    });
    req.on('end', () => {
      res.writeHead(200);
      res.end(String(bytesSeen));
    });
  });

  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  try {
    const addr = server.address();
    assert(addr && typeof addr === 'object');
    let step = 0;
    const body = new ReadableStream<Uint8Array>({
      async pull(controller) {
        if (step === 0) {
          step = 1;
          controller.enqueue(new Uint8Array([1, 2, 3, 4]));
          return;
        }
        if (step === 1) {
          step = 2;
          await secondChunkGate;
          controller.enqueue(new Uint8Array([5, 6, 7, 8]));
          controller.close();
        }
      },
    });

    const res = await fetch(`http://127.0.0.1:${addr.port}/upload`, {
      method: 'PUT',
      body,
      // @ts-expect-error Node/WHATWG fetch streaming body requires half duplex
      duplex: 'half',
    });
    assert.equal(res.status, 200);
    assert.equal(await res.text(), '8');
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});

test('partitionProviders splits disjoint and complete', () => {
  const groups = partitionProviders([1n, 2n, 3n, 4n, 5n, 6n, 7n], 3);
  assert.equal(groups.length, 3);
  const flat = groups.flat();
  assert.equal(flat.length, 7);
  assert.equal(new Set(flat.map(String)).size, 7); // disjoint, complete
  assert.deepEqual(partitionProviders([1n], 3), [[1n]]);
  assert.deepEqual(partitionProviders([], 3), []);
});

test('mergeUploadResults merges copies over one shared CAR', () => {
  const merged = mergeUploadResults([
    { copies: [{ providerId: 1n }], failedAttempts: [{}], complete: false },
    { copies: [{ providerId: 2n }], failedAttempts: [], complete: false },
  ] as never, 2);
  assert.equal((merged.copies ?? []).length, 2);
  assert.equal((merged.failedAttempts ?? []).length, 1);
  assert.equal(merged.complete, true);
});

test('serializeFailedAttempts preserves cause as JSON-safe text', () => {
  const rows = serializeFailedAttempts([
    { providerId: 4n, role: 'secondary', error: 'Commit failed', cause: new Error('timeout after 30s'), explicit: true },
    { providerId: '7', role: 'primary', error: 'Commit failed', cause: 'connection refused' },
    { providerId: 9n, role: 'secondary', error: 'Commit failed' },
    null,
  ]);
  assert.deepEqual(rows[0], { providerId: '4', role: 'secondary', error: 'Commit failed', cause: 'Error: timeout after 30s', explicit: true });
  assert.equal(rows[1].cause, 'connection refused');
  assert.equal(rows[2].cause, undefined); // older SDK without cause
  assert.deepEqual(JSON.parse(JSON.stringify(rows)), rows);
  assert.deepEqual(serializeFailedAttempts(undefined), []);
});

test('filecoinWithCdnEnabled defaults true unless env disables', () => {
  const prev = process.env.HAVEN_FILECOIN_WITH_CDN;
  try {
    delete process.env.HAVEN_FILECOIN_WITH_CDN;
    assert.equal(filecoinWithCdnEnabled(), true);
    process.env.HAVEN_FILECOIN_WITH_CDN = 'false';
    assert.equal(filecoinWithCdnEnabled(), false);
    process.env.HAVEN_FILECOIN_WITH_CDN = '0';
    assert.equal(filecoinWithCdnEnabled(), false);
  } finally {
    if (prev === undefined) {
      delete process.env.HAVEN_FILECOIN_WITH_CDN;
    } else {
      process.env.HAVEN_FILECOIN_WITH_CDN = prev;
    }
  }
});

test('createSynapseWrapper creates a wrapper instance', () => {
  const wrapper = createSynapseWrapper();
  assert.equal(typeof wrapper, 'object');
  assert.equal(wrapper.isConnected, false);
});

test('CID.parse roundtrips v1 CIDs used as upload root', () => {
  const s =
    'bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi';
  assert.equal(CID.parse(s).toString(), s);
});

test('isValidCid validates CID formats correctly', () => {
  // Valid CIDv0
  assert.equal(isValidCid('QmYwAPJzv5CZsnAzt8auqD9BKKy1CjV5v8wRWGW4Y8Y1zT'), true);
  
  // Valid CIDv1
  assert.equal(isValidCid('bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi'), true);
  
  // Invalid CIDs
  assert.equal(isValidCid('invalid'), false);
  assert.equal(isValidCid(''), false);
  assert.equal(isValidCid('Qm'), false); // Too short
  assert.equal(isValidCid('bafy'), false); // Too short
});

test('formatBytes formats bytes correctly', () => {
  assert.equal(formatBytes(0), '0 B');
  assert.equal(formatBytes(1024), '1 KB');
  assert.equal(formatBytes(1024 * 1024), '1 MB');
  assert.equal(formatBytes(1024 * 1024 * 1024), '1 GB');
});

test('SynapseWrapper.validateFileSize validates file sizes', () => {
  const wrapper = createSynapseWrapper();
  
  // Small file should be valid
  const smallResult = wrapper.validateFileSize(1024, false);
  assert.equal(smallResult.valid, true);
  
  // File that's too small
  const tooSmallResult = wrapper.validateFileSize(100, false);
  assert.equal(tooSmallResult.valid, false);
  assert.equal(tooSmallResult.reason, 'TOO_SMALL');
});

test('SynapseWrapper throws when not connected', async () => {
  const wrapper = createSynapseWrapper();
  
  await assert.rejects(
    () => wrapper.upload({ filePath: '/tmp/test.mp4' }),
    /Synapse not connected/
  );
  
  await assert.rejects(
    () => wrapper.getStatus({ cid: 'test' }),
    /Synapse not connected/
  );
  
  await assert.rejects(
    () => wrapper.download({ cid: 'test', outputPath: '/tmp/test.mp4' }),
    /Synapse not connected/
  );
});

test('upload tops up Filecoin Pay runway before readiness check', () => {
  // Regression: upload used to only check readiness and throw
  // "Deposit at least X USDFC" when the Filecoin Pay balance was below the
  // required amount, even with USDFC in the wallet. The wrapper must
  // auto-fund storage runway first.
  const opts = buildStorageFundingOptions(18505657, true);
  assert.equal(opts.targetRunwayDays, DEFAULT_STORAGE_RUNWAY_DAYS);
  assert.equal(opts.pieceSizeBytes, 18505657);
  assert.equal(opts.withCDN, true);
  assert.equal(opts.ensureAllowances, true);
  assert.equal(opts.newDataSetCount, 1);
  assert.equal(DEFAULT_STORAGE_RUNWAY_DAYS, 30);
  // Reusing an existing data set needs no new-dataset lockup funding.
  assert.equal(buildStorageFundingOptions(18505657, true, 0).newDataSetCount, 0);
});

test('synapseCopies defaults to 1, env overrides', () => {
  const prevCopies = process.env.HAVEN_SYNAPSE_COPIES;
  const prevProviders = process.env.HAVEN_SYNAPSE_PROVIDER_IDS;
  try {
    delete process.env.HAVEN_SYNAPSE_COPIES;
    assert.equal(synapseCopies(), 1);
    process.env.HAVEN_SYNAPSE_COPIES = '15';
    assert.equal(synapseCopies(), 15);
    process.env.HAVEN_SYNAPSE_COPIES = '3';
    assert.equal(synapseCopies(), 3);
    process.env.HAVEN_SYNAPSE_COPIES = 'garbage';
    assert.equal(synapseCopies(), 1);
    assert.equal(synapseMinCopies(), 1);
    process.env.HAVEN_SYNAPSE_MIN_COPIES = '5';
    assert.equal(synapseMinCopies(), 5);
    delete process.env.HAVEN_SYNAPSE_MIN_COPIES;
    delete process.env.HAVEN_SYNAPSE_PROVIDER_IDS;
    assert.deepEqual(synapseProviderIds(), []);
    process.env.HAVEN_SYNAPSE_PROVIDER_IDS = '9, 4';
    assert.deepEqual(synapseProviderIds(), [9n, 4n]);
    process.env.HAVEN_SYNAPSE_EXCLUDE_PROVIDER_IDS = '2, x, 7';
    assert.deepEqual(synapseExcludeProviderIds(), [2n, 7n]);
    delete process.env.HAVEN_SYNAPSE_EXCLUDE_PROVIDER_IDS;
    assert.deepEqual(parseProviderIds(['9', 4, 'nope']), [9n, 4n]);
  } finally {
    for (const [key, prev] of [['HAVEN_SYNAPSE_COPIES', prevCopies], ['HAVEN_SYNAPSE_PROVIDER_IDS', prevProviders]] as const) {
      if (prev === undefined) delete process.env[key];
      else process.env[key] = prev;
    }
  }
});

test('resolveReuseDataSetId picks oldest live set on pinned provider', () => {
  const sets = [
    { dataSetId: 52243n, providerId: 2n, isLive: true },
    { dataSetId: 52242n, providerId: 9n, isLive: true },
    { dataSetId: 52241n, providerId: 9n, isLive: false },
  ];
  assert.equal(resolveReuseDataSetId(sets, [9n]), 52242n);
  assert.equal(resolveReuseDataSetId(sets, []), 52242n);
  assert.equal(resolveReuseDataSetId(sets, [7n]), undefined);
  assert.equal(resolveReuseDataSetId([], []), undefined);
});

test('resolveReuseDataSetId prefers the recorded epoch set (item 12)', () => {
  const sets = [
    { dataSetId: 52242n, providerId: 9n, isLive: true },
    { dataSetId: 52244n, providerId: 9n, isLive: true },
  ];
  // Epoch 686 recorded 52244: reusing it beats the oldest-first rule.
  assert.equal(resolveReuseDataSetId(sets, [9n], 52244n), 52244n);
  // A dead or unknown preferred set falls back to oldest-live.
  assert.equal(resolveReuseDataSetId(sets, [9n], 52300n), 52242n);
  // Fresh (first upload of a new epoch) always creates a new set.
  assert.equal(resolveReuseDataSetId(sets, [9n], 52244n, true), undefined);
});

test('resolveReuseDataSetIds picks one live set per distinct provider', () => {
  const sets = [
    { dataSetId: 52245n, providerId: 2n, isLive: true },
    { dataSetId: 52243n, providerId: 2n, isLive: true },
    { dataSetId: 52242n, providerId: 9n, isLive: true },
    { dataSetId: 52244n, providerId: 9n, isLive: true },
    { dataSetId: 52241n, providerId: 4n, isLive: false },
  ];
  // Oldest live set per provider, never two sets on the same SP.
  assert.deepEqual(resolveReuseDataSetIds(sets, [], 2), [52242n, 52243n]);
  // Preferred epoch set leads; the other provider fills the second slot.
  assert.deepEqual(resolveReuseDataSetIds(sets, [], 2, 52244n), [52244n, 52243n]);
  // Not enough distinct live providers -> SDK selection creates the rest.
  assert.equal(resolveReuseDataSetIds(sets, [], 3), undefined);
  // Pins restrict eligible providers.
  assert.equal(resolveReuseDataSetIds(sets, [9n], 2), undefined);
  assert.deepEqual(resolveReuseDataSetIds(sets, [9n], 1), [52242n]);
  // Fresh epoch always goes through SDK selection.
  assert.equal(resolveReuseDataSetIds(sets, [], 2, undefined, true), undefined);
});

function fakeFetch(status: number, headers: Record<string, string>): typeof fetch {
  return (() => Promise.resolve(new Response(status === 206 ? 'x' : 'xxxx', { status, headers }))) as typeof fetch;
}

test('probeRangeCapability accepts only a valid 206 for bytes 0-0', async () => {
  const url = 'https://sp.example/piece/bafkzcib';
  assert.equal(
    (await probeRangeCapability(url, fakeFetch(206, { 'content-range': 'bytes 0-0/1024' }))).rangeCapable,
    true
  );
  assert.equal((await probeRangeCapability(url, fakeFetch(200, {}))).rangeCapable, false);
  assert.equal(
    (await probeRangeCapability(url, fakeFetch(206, { 'content-range': 'bytes 0-99/1024' }))).rangeCapable,
    false
  );
  const failing = (() => Promise.reject(new Error('offline'))) as typeof fetch;
  const res = await probeRangeCapability(url, failing);
  assert.equal(res.rangeCapable, false);
  assert.equal(typeof res.error, 'string');
});
