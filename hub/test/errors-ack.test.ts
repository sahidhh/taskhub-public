// POST /v1/errors/ack and acked_at in the feed. Local Miniflare D1, throwaway tokens.
import { describe, expect, it } from "vitest";
import { call, makeDevice, testEnv } from "./helpers";

const db = testEnv.DB;
const add = async (msg: string) =>
  (await db.prepare(`INSERT INTO errors(source, kind, message, at) VALUES('hub','ack_test',?1,1) RETURNING seq`).bind(msg).first<{ seq: number }>())!.seq;
const acked = async (seq: number) =>
  (await db.prepare(`SELECT acked_at FROM errors WHERE seq = ?1`).bind(seq).first<{ acked_at: number | null }>())!.acked_at;

describe("POST /v1/errors/ack", () => {
  it("owner acks rows up to upto_seq; later rows stay open; the feed shows acked_at", async () => {
    const owner = await makeDevice("owner");
    const a = await add("a"), b = await add("b");
    const res = await call("POST", "/v1/errors/ack", { token: owner.token, body: { upto_seq: a } });
    expect(res.status).toBe(200);
    expect(((await res.json()) as { acked: number }).acked).toBeGreaterThanOrEqual(1);
    expect(await acked(a)).toBeGreaterThan(0);
    expect(await acked(b)).toBeNull();
    const feed = await call("GET", `/v1/errors?since=${a - 1}&limit=2`, { token: owner.token });
    const rows = ((await feed.json()) as { errors: { seq: number; acked_at: number | null }[] }).errors;
    expect(rows[0].acked_at).toBeGreaterThan(0);
    expect(rows[1].acked_at).toBeNull();
  });

  it("a second ack does not move acked_at", async () => {
    const owner = await makeDevice("owner");
    const a = await add("c");
    await call("POST", "/v1/errors/ack", { token: owner.token, body: { upto_seq: a } });
    const first = await acked(a);
    await call("POST", "/v1/errors/ack", { token: owner.token, body: { upto_seq: a } });
    expect(await acked(a)).toBe(first);
  });

  it("rejects a bad upto_seq with 422", async () => {
    const owner = await makeDevice("owner");
    for (const body of [{}, { upto_seq: "1" }, { upto_seq: -1 }, { upto_seq: 1.5 }, null]) {
      const res = await call("POST", "/v1/errors/ack", { token: owner.token, body });
      expect(res.status, JSON.stringify(body)).toBe(422);
    }
  });

  it("non-owner scopes get 403, no token gets 401", async () => {
    const a = await add("d");
    for (const scope of ["device", "web", "worker", "service:freeze"]) {
      const d = await makeDevice(scope);
      expect((await call("POST", "/v1/errors/ack", { token: d.token, body: { upto_seq: a } })).status, scope).toBe(403);
    }
    expect((await call("POST", "/v1/errors/ack", { body: { upto_seq: a } })).status).toBe(401);
    expect(await acked(a)).toBeNull();
  });
});
