// SPDX-License-Identifier: MIT
// The browser's sealing is Python's (docs/specs/managed-connectors-and-skills.md, MC-19):
// with each vector's key and nonce it makes the envelope `contracts/sealing.py` made, byte
// for byte, which the registrar opens (`test_sealing_browser.py` opens the same envelopes);
// the associated data is the pinned bytes; and nothing is sealed that the registrar would
// refuse, a value never named in a refusal.
import { describe, expect, it } from 'vitest';
import fixture from './sealing.fixtures.json';
import {
  associatedData,
  type Bound,
  checkedBound,
  checkedValues,
  decoded,
  type Envelope,
  keyId,
  MAX_PLAINTEXT,
  MAX_VALUE,
  newWrite,
  plaintext,
  printable,
  seal,
  sealedNow,
  SealingError,
} from './sealing';

const ECDH = { name: 'ECDH', namedCurve: 'P-256' } as const;
const LABEL = new TextEncoder().encode('sandbox-science managed credential v1');
const key = fixture.registrar.key;
/** A vector as `make_sealing_fixture` writes it and `test_sealing_browser.py` checks it. */
interface Case {
  name: string;
  seed: string;
  ephemeral: JsonWebKey;
  nonce: string;
  bound: Bound;
  values: Record<string, string>;
  associated_data: string;
  plaintext: string;
  envelope: Envelope;
}
const cases = fixture.cases as unknown as Case[];
const bound = (found: Case): Bound => found.bound;

async function pair(jwk: JsonWebKey): Promise<CryptoKeyPair> {
  const { d: _d, ...open } = jwk;
  return {
    privateKey: await crypto.subtle.importKey('jwk', jwk, ECDH, false, ['deriveBits']),
    publicKey: await crypto.subtle.importKey('jwk', open, ECDH, true, []),
  };
}

/** What the registrar does with its private key, done here with WebCrypto. */
async function open(envelope: Envelope, given: Bound): Promise<unknown> {
  const subtle = crypto.subtle;
  const mine = await subtle.importKey('jwk', fixture.registrar.jwk, ECDH, false, ['deriveBits']);
  const theirs = decoded(envelope.ephemeral);
  const sender = await subtle.importKey('raw', theirs, ECDH, false, []);
  const shared = await subtle.deriveBits({ name: 'ECDH', public: sender }, mine, 256);
  const material = await subtle.importKey('raw', shared, 'HKDF', false, ['deriveKey']);
  const salt = new Uint8Array([...theirs, ...decoded(key.key)]);
  const aes = await subtle.deriveKey(
    { name: 'HKDF', hash: 'SHA-256', salt, info: LABEL },
    material,
    { name: 'AES-GCM', length: 256 },
    false,
    ['decrypt'],
  );
  const opened = await subtle.decrypt(
    {
      name: 'AES-GCM',
      iv: decoded(envelope.nonce),
      additionalData: associatedData(given, envelope.key),
    },
    aes,
    decoded(envelope.sealed),
  );
  return JSON.parse(new TextDecoder().decode(opened));
}

const TWO: Bound = {
  deployment: 'research/atlas-test',
  server: 'papers',
  write: '0'.repeat(31) + '1',
  sealed_at: 1765790000000,
  provider: 'ss-mcp-papers',
  headers: { 'CF-Access-Client-Secret': 'SECRET', 'CF-Access-Client-Id': 'CLIENT_ID' },
  scheme: null,
};
const SECRET = 'test-secret-sealed-in-the-browser-0123';

describe('sealing in the browser', () => {
  it.each(cases.map((item) => [item.name, item] as const))(
    'makes Python’s envelope byte for byte: %s',
    async (_name, item) => {
      const made = await seal(key, bound(item), item.values, {
        ephemeral: await pair(item.ephemeral),
        nonce: decoded(item.nonce),
      });
      expect(made).toEqual(item.envelope);
      const text = new TextDecoder();
      expect(text.decode(associatedData(bound(item), key.id))).toBe(item.associated_data);
      expect(text.decode(plaintext(item.values))).toBe(item.plaintext);
      expect(await open(made, bound(item))).toEqual(item.values);
    },
  );

  it('makes the associated data the Python test pins, byte for byte', () => {
    // test_sealing.py, test_the_associated_data_is_the_documented_canonical_json.
    expect(new TextDecoder().decode(associatedData(TWO, 'ab'.repeat(32)))).toBe(
      '{"deployment":"research/atlas-test","headers":[["CF-Access-Client-Id","CLIENT_ID"],' +
        '["CF-Access-Client-Secret","SECRET"]],"key":"' +
        'ab'.repeat(32) +
        '","provider":"ss-mcp-papers","scheme":null,"sealed_at":1765790000000,' +
        '"server":"papers","version":1,"write":"' +
        '0'.repeat(31) +
        '1"}',
    );
  });

  it('sorts the headers by code unit, never by the locale', () => {
    const mixed = { ...TWO, headers: { 'x-lower': 'LOWER_KEY', 'X-Upper': 'UPPER_KEY' } };
    const text = new TextDecoder().decode(associatedData(mixed, 'ab'.repeat(32)));
    expect(text).toContain('[["X-Upper","UPPER_KEY"],["x-lower","LOWER_KEY"]]');
  });

  it('seals with a key and a nonce of its own each time, which the registrar opens', async () => {
    const values = { CLIENT_ID: 'test-secret-id', SECRET };
    const one = await seal(key, TWO, values);
    const two = await seal(key, TWO, values);
    expect(one.ephemeral).not.toBe(two.ephemeral);
    expect(one.nonce).not.toBe(two.nonce);
    expect(await open(one, TWO)).toEqual(values);
    expect(JSON.stringify(one)).not.toContain(SECRET);
    // Moved to another server or write, it does not open.
    await expect(open(one, { ...TWO, server: 'notes' })).rejects.toThrow();
    await expect(open(one, { ...TWO, write: newWrite() })).rejects.toThrow();
  });

  it('computes the key’s ID from its point and refuses a key that disagrees with itself', async () => {
    expect(await keyId(key)).toBe(key.id);
    const values = { CLIENT_ID: 'test-secret-id', SECRET };
    await expect(seal({ ...key, id: 'f'.repeat(64) }, TWO, values)).rejects.toThrow(SealingError);
    // The deployment sealed for is the bound's: the page knows none of its own to check the
    // key's against, and takes the key's (review of M6). The registrar of another deployment
    // opens none of it.
    const other = { ...TWO, deployment: 'research/other' };
    const elsewhere = await seal(key, other, values);
    await expect(open(elsewhere, TWO)).rejects.toThrow();
    expect(await open(elsewhere, other)).toEqual(values);
    const flipped = decoded(key.key);
    flipped[64] = flipped[64]! ^ 1; // no longer on the curve
    const off = btoa(String.fromCharCode(...flipped))
      .replaceAll('+', '-')
      .replaceAll('/', '_')
      .replace(/=+$/, '');
    await expect(seal({ deployment: key.deployment, key: off }, TWO, values)).rejects.toThrow(
      'not a point of P-256',
    );
    const made = await seal({ deployment: key.deployment, key: key.key }, TWO, values);
    expect(made.key).toBe(key.id);
  });

  it('keeps each sealing later than the page’s last, within one millisecond too', () => {
    const first = sealedNow(1765790000000);
    const second = sealedNow(1765790000000);
    const earlier = sealedNow(1765780000000);
    expect(second).toBe(first + 1);
    expect(earlier).toBe(second + 1);
    expect(Number.isSafeInteger(sealedNow())).toBe(true);
    expect(newWrite()).toMatch(/^[0-9a-f]{32}$/);
  });

  it('agrees with Python’s isprintable on every case the fixture names', () => {
    for (const item of fixture.printable)
      expect([item.name, printable(item.text)]).toEqual([item.name, item.printable]);
  });

  it('refuses values the registrar would, naming the key and never the value', async () => {
    const keys = ['CLIENT_ID', 'SECRET'];
    const refused: Record<string, string>[] = [
      { CLIENT_ID: 'id' },
      { CLIENT_ID: 'id', SECRET, OTHER: 'x' },
      { CLIENT_ID: '', SECRET },
      { CLIENT_ID: 'id', SECRET: `${SECRET} nbsp` },
      { CLIENT_ID: 'id', SECRET: `${SECRET}‍zwj` },
      { CLIENT_ID: 'id', SECRET: `${SECRET}\nbreak` },
      { CLIENT_ID: 'id', SECRET: 'a'.repeat(MAX_VALUE + 1) },
    ];
    for (const values of refused) {
      const error = (() => {
        try {
          checkedValues(values, keys);
        } catch (caught) {
          return caught as Error;
        }
        return null;
      })();
      expect(error).toBeInstanceOf(SealingError);
      expect(error!.message).not.toContain(SECRET);
      await expect(seal(key, TWO, values)).rejects.toThrow(SealingError);
    }
    // Characters, as Python counts them: an astral character is one, not two UTF-16 units.
    const astral = '\u{1f511}'.repeat(MAX_VALUE / 2 + 1);
    expect(astral.length).toBeGreaterThan(MAX_VALUE);
    expect(checkedValues({ CLIENT_ID: astral, SECRET }, keys)).toBeTruthy();
    // The values together, as UTF-8 JSON, at most MAX_PLAINTEXT bytes.
    const sixteen = Object.fromEntries(
      Array.from({ length: 16 }, (_, at) => [`K${at}`, 'a'.repeat(MAX_VALUE)]),
    );
    expect(() => checkedValues(sixteen, Object.keys(sixteen).sort())).toThrow(/together/);
    const full = { CLIENT_ID: 'id', SECRET: '\u{1f511}'.repeat(8184) + 'é' };
    expect(plaintext(full).length).toBe(MAX_PLAINTEXT);
    expect(checkedValues(full, keys)).toBe(full);
  });

  it('refuses a bound the registrar would not take', () => {
    const wrong: Partial<Bound>[] = [
      { server: 'Not_A_Server' },
      { write: 'xyz' },
      { sealed_at: 1.5 },
      { headers: {} },
      { headers: { 'A-Header': 'K', 'a-header': 'L' } },
      { headers: { 'X-Key': 'lower' } },
      { scheme: 'Bearer token' },
      { provider: 'Has Spaces' },
    ];
    for (const change of wrong)
      expect(() => checkedBound({ ...TWO, ...change })).toThrow(SealingError);
    expect(checkedBound(TWO)).toBe(TWO);
  });
});
