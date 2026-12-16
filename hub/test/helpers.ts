// Test helpers: throwaway devices and tokens, and a direct call into the worker.
import { env } from "cloudflare:workers";
import { sha256Hex } from "../src/auth";
import { handle, type Env } from "../src/index";

export const testEnv = env as unknown as Env;
/** Pass to setClock(). The real config never sets DEV_CLOCK. */
export const DEV = { DEV_CLOCK: "1" };

const ctx = { waitUntil() {}, passThroughOnException() {} } as unknown as ExecutionContext;

export function randomToken(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(32));
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

export type TestDevice = { id: string; token: string; hash: string; scope: string };

let counter = 0;

export async function makeDevice(scope: string, created = Date.now()): Promise<TestDevice> {
  const token = randomToken();
  const hash = await sha256Hex(token);
  const id = `dev-${scope.replace(/[^a-z0-9]/g, "_")}-${++counter}-${hash.slice(0, 6)}`;
  await testEnv.DB.prepare(
    `INSERT INTO devices(id, name, scope, token_hash, created) VALUES(?1, ?2, ?3, ?4, ?5)`,
  )
    .bind(id, id, scope, hash, created)
    .run();
  return { id, token, hash, scope };
}

/** Swap in a new token; the old one stays valid until `validUntil` (ms). */
export async function rotateDevice(d: TestDevice, validUntil: number): Promise<TestDevice> {
  const token = randomToken();
  const hash = await sha256Hex(token);
  await testEnv.DB.prepare(
    `UPDATE devices SET prev_token_hash = token_hash, prev_valid_until = ?1, token_hash = ?2 WHERE id = ?3`,
  )
    .bind(validUntil, hash, d.id)
    .run();
  return { ...d, token, hash };
}

export async function revokeDevice(d: TestDevice, at = Date.now()): Promise<void> {
  await testEnv.DB.prepare(`UPDATE devices SET revoked_at = ?1 WHERE id = ?2`).bind(at, d.id).run();
}

export type CallOpts = { token?: string; headers?: Record<string, string>; body?: unknown };

export async function call(method: string, path: string, opts: CallOpts = {}): Promise<Response> {
  const headers: Record<string, string> = { ...(opts.headers ?? {}) };
  if (opts.token) headers.authorization = `Bearer ${opts.token}`;
  let body: string | undefined;
  if (opts.body !== undefined) {
    body = JSON.stringify(opts.body);
    headers["content-type"] = "application/json";
  }
  return handle(new Request(`http://hub.test${path}`, { method, headers, body }), testEnv, ctx);
}
