import assert from 'node:assert/strict';
import test from 'node:test';
import { stringifyForRpc } from './json-safe.ts';

test('stringifyForRpc serializes bigint values as strings', () => {
  const payload = {
    dataSetId: 42n,
    copies: [{ pieceId: 7n, providerId: 3n }],
  };
  const json = stringifyForRpc(payload);
  assert.equal(json, '{"dataSetId":"42","copies":[{"pieceId":"7","providerId":"3"}]}');
  let threw = false;
  try {
    JSON.stringify(payload);
  } catch {
    threw = true;
  }
  assert.equal(threw, true);
});
