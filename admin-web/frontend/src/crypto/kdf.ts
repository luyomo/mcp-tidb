import { argon2id } from 'hash-wasm'

/**
 * Argon2id parameters. These MUST stay in lock-step with the backend
 * (`pytidb/ext/mcp/crypto.py`); a `K_user` derived here can only open a
 * credential the server sealed with the same parameters.
 */
const ARGON2_TIME_COST = 3
const ARGON2_MEMORY_KIB = 64 * 1024
const ARGON2_PARALLELISM = 1
const K_USER_LEN = 32

/** Decode standard base64 into raw bytes. */
export function base64ToBytes(value: string): Uint8Array {
  const binary = atob(value)
  const bytes = new Uint8Array(binary.length)
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i)
  }
  return bytes
}

/** Encode raw bytes as standard base64. */
export function bytesToBase64(bytes: Uint8Array): string {
  let binary = ''
  for (const byte of bytes) {
    binary += String.fromCharCode(byte)
  }
  return btoa(binary)
}

/**
 * Derive the 32-byte `K_user` from the master passphrase, entirely in the
 * browser. The passphrase never leaves the page; only the base64-encoded
 * `K_user` is sent to the API.
 */
export async function deriveKUser(
  passphrase: string,
  argon2SaltB64: string,
): Promise<string> {
  const salt = base64ToBytes(argon2SaltB64)
  const hash = await argon2id({
    password: passphrase,
    salt,
    iterations: ARGON2_TIME_COST,
    memorySize: ARGON2_MEMORY_KIB,
    parallelism: ARGON2_PARALLELISM,
    hashLength: K_USER_LEN,
    outputType: 'binary',
  })
  return bytesToBase64(hash)
}
