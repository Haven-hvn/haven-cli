/**
 * Tests for single-block CAR packing.
 *
 * Strongest oracle: for a file that fits in one UnixFS chunk, our root CID
 * must equal the reference `filecoin-pin` builder's root (a single-chunk
 * raw-leaf UnixFS file has exactly this root). Weaker oracles (manual CAR
 * framing parse, independent SHA-256) cover the byte layout.
 */
import assert from 'node:assert/strict';
import { mkdtemp, rm, stat, truncate, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { createUnixfsCarBuilder } from 'filecoin-pin/core/unixfs';
import {
  buildSingleBlockCar,
  buildSingleBlockCarPrefix,
  encodeVarint,
  hashFileSha256,
  openSingleBlockCarStream,
  packSingleBlockCar,
  removeSingleBlockCar,
  sha256Reference,
  shouldPackSingleBlock,
  SINGLE_BLOCK_THRESHOLD_BYTES,
} from './single-block-car.ts';

/** Deterministic pseudo-random fill (xorshift32) — avoids getRandomValues quotas. */
function fillPseudoRandom(data: Uint8Array, seed: number): void {
  let x = seed >>> 0 || 1;
  for (let i = 0; i < data.length; i++) {
    x ^= x << 13;
    x >>>= 0;
    x ^= x >> 17;
    x ^= x << 5;
    x >>>= 0;
    data[i] = x & 0xff;
  }
}

function decodeVarint(buf: Uint8Array, offset: number): { value: number; size: number } {
  let value = 0;
  let shift = 0;
  let size = 0;
  while (true) {
    const b = buf[offset + size];
    size++;
    value += (b & 0x7f) * 2 ** shift;
    if ((b & 0x80) === 0) break;
    shift += 7;
    assert(size < 10, 'varint too long');
  }
  return { value, size };
}

test('encodeVarint matches known vectors', () => {
  assert.deepEqual([...encodeVarint(0)], [0x00]);
  assert.deepEqual([...encodeVarint(1)], [0x01]);
  assert.deepEqual([...encodeVarint(127)], [0x7f]);
  assert.deepEqual([...encodeVarint(128)], [0x80, 0x01]);
  assert.deepEqual([...encodeVarint(300)], [0xac, 0x02]);
});

test('sha256Reference matches FIPS 180-4 vector', () => {
  const got = [...sha256Reference(new TextEncoder().encode('abc'))]
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
  assert.equal(got, 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad');
});

test('packSingleBlockCar emits one raw block that round-trips', async () => {
  const data = new Uint8Array(100_000);
  fillPseudoRandom(data, 0x12345678);
  const { carBytes, rootCid } = await packSingleBlockCar(data);

  // Header frame.
  let off = 0;
  const headerLen = decodeVarint(carBytes, off);
  off += headerLen.size;
  const header = carBytes.slice(off, off + headerLen.value);
  off += headerLen.value;
  // dag-cbor {roots: [tag42 bytes(37) 0x00 <cid>], version: 1}: CID sits at
  // header[12 .. 12+37): 12-byte prefix then 0x00 0x01 0x55 0x12 0x20 + digest.
  assert.equal(header[0], 0xa2);
  const cidBytes = header.slice(12, 12 + 37);
  assert.deepEqual([...cidBytes.slice(0, 5)], [0x00, 0x01, 0x55, 0x12, 0x20]);

  // Single block frame, then EOF.
  const blockLen = decodeVarint(carBytes, off);
  off += blockLen.size;
  assert.equal(blockLen.value, 36 + data.length);
  assert.deepEqual(carBytes.slice(off, off + 36), cidBytes.slice(1));
  off += 36;
  assert.deepEqual(carBytes.slice(off, off + data.length), data);
  off += data.length;
  assert.equal(off, carBytes.length, 'CAR must contain exactly one block');

  // Root CID recomputed independently of crypto.subtle.
  const digest = sha256Reference(data);
  assert.deepEqual(cidBytes.slice(5), digest);
  assert(rootCid.startsWith('bafk'), `raw root CID expected, got ${rootCid}`);
});

test('single-block root matches UnixFS builder root for sub-chunk file', async () => {
  // Under the 1 MiB profile chunk size the reference builder emits a single
  // raw-leaf chunk, so its root must equal ours exactly.
  const dir = await mkdtemp(join(tmpdir(), 'haven-sbcar-test-'));
  try {
    const path = join(dir, 'small.bin');
    const data = new Uint8Array(300_000);
    fillPseudoRandom(data, 0xdeadbeef);
    await writeFile(path, data);

    const { rootCid } = await packSingleBlockCar(data);

    const builder = createUnixfsCarBuilder();
    const built = await builder.buildCar(path);
    try {
      assert.equal(rootCid, built.rootCid.toString(), 'roots must match the reference builder');
    } finally {
      await builder.cleanup(built.carPath).catch(() => {});
    }
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test('buildSingleBlockCar writes a temp CAR and removes it', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'haven-sbcar-test-'));
  try {
    const path = join(dir, 'audio.mp3');
    await writeFile(path, new TextEncoder().encode('fake mp3 bytes'));
    assert(await shouldPackSingleBlock(path));

    const { carPath, rootCid } = await buildSingleBlockCar(path);
    assert(rootCid.startsWith('bafk'));
    assert((await stat(carPath)).size > 0);
    await removeSingleBlockCar(carPath);
    await assert.rejects(() => stat(carPath), { code: 'ENOENT' });
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test('oversize files are rejected (fall back to chunked builder)', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'haven-sbcar-test-'));
  try {
    const path = join(dir, 'big.bin');
    await writeFile(path, new Uint8Array(8));
    // Sparse-extend past the threshold without writing 32 MiB.
    await truncate(path, SINGLE_BLOCK_THRESHOLD_BYTES + 1);
    assert.equal(await shouldPackSingleBlock(path), false);
    await assert.rejects(() => buildSingleBlockCar(path), Error);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test('missing path is not single-block eligible', async () => {
  assert.equal(await shouldPackSingleBlock('/nonexistent/haven-xyz-123'), false);
});

test('openSingleBlockCarStream matches packSingleBlockCar byte-for-byte with bounded chunks', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'haven-sbcar-test-'));
  try {
    const path = join(dir, 'streamed.bin');
    const data = new Uint8Array(600_000);
    fillPseudoRandom(data, 0xabcdef01);
    await writeFile(path, data);

    const { digest, size } = await hashFileSha256(path, 64 * 1024);
    assert.equal(size, data.length);
    const { prefix, rootCid, carByteLength } = buildSingleBlockCarPrefix(digest, size);
    const packed = await packSingleBlockCar(data);
    assert.equal(rootCid, packed.rootCid);
    assert.equal(carByteLength, packed.carBytes.length);

    const { stream, close } = openSingleBlockCarStream(path, prefix, {
      chunkSize: 64 * 1024,
      expectedDataLength: size,
    });
    try {
      const reader = stream.getReader();
      const chunks: Uint8Array[] = [];
      let maxChunk = 0;
      let total = 0;
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        chunks.push(value);
        total += value.byteLength;
        if (value.byteLength > maxChunk) maxChunk = value.byteLength;
      }
      assert.equal(total, carByteLength);
      assert(maxChunk <= 64 * 1024, `expected chunk <= 64 KiB, got ${maxChunk}`);
      assert(chunks.length > 2, 'expected multiple chunks');
      const merged = new Uint8Array(total);
      let off = 0;
      for (const c of chunks) {
        merged.set(c, off);
        off += c.byteLength;
      }
      assert.deepEqual(merged, packed.carBytes);
    } finally {
      close();
    }
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
