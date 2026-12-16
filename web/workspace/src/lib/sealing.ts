// SPDX-License-Identifier: MIT
/**
 * A managed server's credential sealed in the browser before the form is sent
 * (docs/specs/managed-connectors-and-skills.md, MC-18 to MC-22), exactly as
 * `contracts/sealing.py` seals it, so that only the registrar opens it, and only for the
 * deployment, server, write, time, provider and headers it was sealed for:
 *
 * - ECDH on P-256 between a key made for this envelope alone and the registrar's public key;
 * - HKDF-SHA-256 of the shared secret, salted with the envelope's point then the registrar's
 *   (each 65 bytes, uncompressed), with the info `sandbox-science managed credential v1`;
 * - AES-256-GCM under that key with a random 12-byte nonce, over the values' JSON, with the
 *   associated data `associatedData` makes, its 16-byte tag at its end.
 *
 * The associated data is the JSON of the bound's fields with its keys in sorted order,
 * `"scheme": null` for a server with none (never left out), the headers as `[header, key]`
 * pairs sorted by code unit (the default `sort()`, never `localeCompare`), `sealed_at` an
 * integer of milliseconds kept later than the page's last (`sealedNow`), and the sealing
 * key's ID computed here as the SHA-256 of its point, never taken from the `id` served with
 * it. A value is 1 to 8,192 characters, each printable as Python's `str.isprintable` has
 * it, and the values' JSON is at most 32 KiB as UTF-8, as the registrar counts again.
 * `sealing.fixtures.json` holds vectors the Python side makes and opens, which these
 * functions must make byte for byte (`sealing.test.ts`).
 *
 * The values exist only as the strings the form held and the plaintext's bytes, which are
 * overwritten once sealed; the envelope alone leaves the page.
 */

export const VERSION = 1;
const LABEL = new TextEncoder().encode('sandbox-science managed credential v1');
export const MAX_VALUE = 8192;
export const MAX_KEYS = 16;
export const MAX_PLAINTEXT = 32 * 1024;
const POINT = 65;

const DEPLOYMENT = /^[a-z0-9][a-z0-9.:/-]{0,126}$/;
const SERVER = /^[a-z0-9](?:[a-z0-9-]{0,54}[a-z0-9])?$/;
const PROVIDER = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const HEADER = /^[A-Za-z0-9-]{1,128}$/;
const KEY = /^[A-Z][A-Z0-9_]{0,127}$/;
const SCHEME = /^[A-Za-z][A-Za-z0-9-]{0,31}$/;
const WRITE = /^[0-9a-f]{32}$/;
const BASE64URL = /^[A-Za-z0-9_-]+$/;
/** Python's `str.isprintable`: no character of Unicode's categories C or Z but the space. */
export const PRINTABLE = /^(?:[^\p{C}\p{Z}]| )+$/u;

/** The registrar's public key as the workspace serves it (`GET /api/v0/managed/key`). */
export interface SealingKey {
  deployment: string;
  /** The uncompressed P-256 point, base64url. */
  key: string;
  /** The ID served with it, which must be the one its point gives. */
  id?: string;
}

/** What an envelope is sealed for: its associated data. */
export interface Bound {
  deployment: string;
  server: string;
  write: string;
  sealed_at: number;
  provider: string;
  headers: Record<string, string>;
  scheme: string | null;
}

/** Sealed values (MC-19): never shown, kept or sent anywhere but the credential route. */
export interface Envelope {
  version: 1;
  key: string;
  write: string;
  sealed_at: number;
  ephemeral: string;
  nonce: string;
  sealed: string;
}

/** A credential that cannot be sealed as asked. Its message names no value. */
export class SealingError extends Error {}

export function encoded(bytes: Uint8Array): string {
  let text = '';
  for (let at = 0; at < bytes.length; at += 8192)
    text += String.fromCharCode(...bytes.subarray(at, at + 8192));
  return btoa(text).replaceAll('+', '-').replaceAll('/', '_').replace(/=+$/, '');
}

/** Bytes of one buffer of their own, as WebCrypto takes them. */
type Bytes = Uint8Array<ArrayBuffer>;

export function decoded(text: string): Bytes {
  if (!BASE64URL.test(text)) throw new SealingError('not base64url');
  const plain = atob(text.replaceAll('-', '+').replaceAll('_', '/'));
  const bytes = new Uint8Array(plain.length);
  for (let at = 0; at < plain.length; at += 1) bytes[at] = plain.charCodeAt(at);
  return bytes;
}

const hex = (bytes: Uint8Array) =>
  Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');

/** A sealing key's ID: the SHA-256 of its point, as Python's `SealingKey.id`. */
export async function keyId(key: SealingKey): Promise<string> {
  const point = decoded(key.key);
  return hex(new Uint8Array(await crypto.subtle.digest('SHA-256', point)));
}

let last = 0;

/** The time of a sealing now, in milliseconds since the Unix epoch, later than any this
 * page gave before (`max(Date.now(), last + 1)`), so that a server's two settings sealed
 * within a millisecond keep their order, as Python's `sealed_now`. */
export function sealedNow(now: number = Date.now()): number {
  last = Math.max(Math.floor(now), last + 1);
  return last;
}

/** A fresh write ID: 128 random bits, which control takes once. */
export function newWrite(): string {
  return hex(crypto.getRandomValues(new Uint8Array(16)));
}

/** The provider keys the plaintext holds, sorted, as Python's `Bound.keys`. */
export function keysOf(bound: Bound): string[] {
  return [...new Set(Object.values(bound.headers))].sort();
}

/** `bound`, checked as Python's `Bound` checks it, so that nothing is sealed that the
 * registrar would refuse to take. */
export function checkedBound(bound: Bound): Bound {
  const names = Object.keys(bound.headers);
  const fine =
    DEPLOYMENT.test(bound.deployment) &&
    SERVER.test(bound.server) &&
    WRITE.test(bound.write) &&
    Number.isSafeInteger(bound.sealed_at) &&
    bound.sealed_at >= 0 &&
    PROVIDER.test(bound.provider) &&
    names.length >= 1 &&
    names.length <= MAX_KEYS &&
    names.every((name) => HEADER.test(name) && KEY.test(bound.headers[name]!)) &&
    new Set(names.map((name) => name.toLowerCase())).size === names.length &&
    (bound.scheme === null || SCHEME.test(bound.scheme));
  if (!fine) throw new SealingError('the server cannot take a sealed credential as it stands');
  return bound;
}

/** The AEAD's associated data for the sealing key `key` (its ID): the bound's JSON with
 * its keys sorted, no spaces, ASCII only, as Python's `Bound.associated_data`. */
export function associatedData(bound: Bound, key: string): Bytes {
  const headers = Object.keys(bound.headers)
    .sort()
    .map((name) => [name, bound.headers[name]!]);
  // Inserted in sorted order, which JSON.stringify keeps.
  const document = {
    deployment: bound.deployment,
    headers,
    key,
    provider: bound.provider,
    scheme: bound.scheme,
    sealed_at: bound.sealed_at,
    server: bound.server,
    version: VERSION,
    write: bound.write,
  };
  const text = JSON.stringify(document);
  if (!/^[\x20-\x7e]*$/.test(text)) throw new SealingError('the associated data is not ASCII');
  return new TextEncoder().encode(text);
}

/** Whether `value` is printable, as Python's `str.isprintable` has it. */
export function printable(value: string): boolean {
  return PRINTABLE.test(value);
}

/** `values`, once each of `keys` has one and nothing else does, each printable and of at
 * most `MAX_VALUE` characters, and all of them at most `MAX_PLAINTEXT` bytes together, as
 * Python's `checked_values`; the messages name keys, never values. */
export function checkedValues(
  values: Record<string, string>,
  keys: readonly string[],
): Record<string, string> {
  const given = Object.keys(values).sort();
  if (given.length !== keys.length || given.some((key, at) => key !== keys[at]))
    throw new SealingError(`the values are not exactly those of ${keys.join(', ')}`);
  for (const key of given) {
    const value = values[key]!;
    const characters = Array.from(value).length;
    if (characters === 0 || characters > MAX_VALUE)
      throw new SealingError(`${key}'s value is not 1 to ${MAX_VALUE} characters`);
    if (!printable(value))
      throw new SealingError(
        `${key}'s value has a character that is not printable: a control, format, ` +
          'unassigned or separator character other than the space, such as NBSP',
      );
  }
  const bytes = plaintext(values);
  const size = bytes.length;
  bytes.fill(0);
  if (size > MAX_PLAINTEXT)
    throw new SealingError(`the values are over ${MAX_PLAINTEXT} bytes together, as UTF-8 JSON`);
  return values;
}

/** What is sealed: the values by key as JSON with no spaces, its keys sorted, as UTF-8. */
export function plaintext(values: Record<string, string>): Bytes {
  const sorted: Record<string, string> = {};
  for (const key of Object.keys(values).sort()) sorted[key] = values[key]!;
  return new TextEncoder().encode(JSON.stringify(sorted));
}

/** Fixed in place of the envelope's own key and nonce: for the test vectors only. */
export interface Chosen {
  ephemeral: CryptoKeyPair;
  nonce: Uint8Array<ArrayBuffer>;
}

/**
 * `values` sealed to `key` for `bound` (MC-19). The key's point must be a P-256 point and
 * its ID the one its point gives; refused otherwise, as a served key that disagrees with
 * itself is not to be trusted. The deployment sealed for is the bound's, which the page
 * takes from the key: it knows no deployment of its own to check the key against, so
 * trusting the key is trusting the workspace that serves it and the page (MC-19,
 * docs/THREAT-MODEL.md). The registrar opens only an envelope bound to its own.
 */
export async function seal(
  key: SealingKey,
  bound: Bound,
  values: Record<string, string>,
  chosen?: Chosen,
): Promise<Envelope> {
  const subtle = crypto.subtle;
  const point = decoded(key.key);
  if (point.length !== POINT || point[0] !== 4)
    throw new SealingError('the sealing key is not an uncompressed P-256 point');
  const id = await keyId(key);
  if (key.id !== undefined && key.id !== id)
    throw new SealingError("the sealing key's ID is not the one its point gives");
  checkedBound(bound);
  checkedValues(values, keysOf(bound));
  let recipient: CryptoKey;
  try {
    recipient = await subtle.importKey(
      'raw',
      point,
      { name: 'ECDH', namedCurve: 'P-256' },
      false,
      [],
    );
  } catch {
    throw new SealingError('the sealing key is not a point of P-256');
  }
  const own =
    chosen?.ephemeral ??
    (await subtle.generateKey({ name: 'ECDH', namedCurve: 'P-256' }, false, ['deriveBits']));
  const ownPoint = new Uint8Array(await subtle.exportKey('raw', own.publicKey));
  const shared = new Uint8Array(
    await subtle.deriveBits({ name: 'ECDH', public: recipient }, own.privateKey, 256),
  );
  const material = await subtle.importKey('raw', shared, 'HKDF', false, ['deriveKey']);
  shared.fill(0);
  const salt = new Uint8Array(POINT * 2);
  salt.set(ownPoint);
  salt.set(point, POINT);
  const aes = await subtle.deriveKey(
    { name: 'HKDF', hash: 'SHA-256', salt, info: LABEL },
    material,
    { name: 'AES-GCM', length: 256 },
    false,
    ['encrypt'],
  );
  const nonce = chosen?.nonce ?? crypto.getRandomValues(new Uint8Array(12));
  const data = plaintext(values);
  try {
    const sealed = new Uint8Array(
      await subtle.encrypt(
        { name: 'AES-GCM', iv: nonce, additionalData: associatedData(bound, id), tagLength: 128 },
        aes,
        data,
      ),
    );
    return {
      version: VERSION,
      key: id,
      write: bound.write,
      sealed_at: bound.sealed_at,
      ephemeral: encoded(ownPoint),
      nonce: encoded(nonce),
      sealed: encoded(sealed),
    };
  } finally {
    data.fill(0);
  }
}
