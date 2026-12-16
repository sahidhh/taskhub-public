// POST /v1/errors for the freeze watcher. Local Miniflare D1, throwaway tokens.
import { beforeAll, describe, expect, it } from "vitest";
import { call, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
const uniq = () => crypto.randomUUID();
const post = (token: string | undefined, body: unknown) => call("POST", "/v1/errors", { token, body });
const rows = async (kind: string) =>
  (await db.prepare(`SELECT seq, source, kind, message, context, at FROM errors WHERE kind = ?1 ORDER BY seq`).bind(kind).all<Record<string, unknown>>()).results;

let freeze: TestDevice;
beforeAll(async () => {
  freeze = await makeDevice("service:freeze");
});

describe("POST /errors", () => {
  it("service:freeze stores a freeze_* error and the owner reads it back", async () => {
    const owner = await makeDevice("owner");
    const context = { task: uniq(), field: "priority", baseline: "high", file: "low", hub: "med" };
    const res = await post(freeze.token, { kind: "freeze_conflict", message: "priority conflict", context });
    expect(res.status).toBe(201);
    const body = (await res.json()) as { seq: number; stored: boolean };
    expect(body.stored).toBe(true);
    const feed = await call("GET", `/v1/errors?since=${body.seq - 1}&limit=1`, { token: owner.token });
    const got = ((await feed.json()) as { errors: Record<string, unknown>[] }).errors[0];
    expect(got).toMatchObject({ seq: body.seq, source: "freeze", kind: "freeze_conflict", message: "priority conflict" });
    expect(JSON.parse(got.context as string)).toEqual(context);
  });

  it("accepts freeze_body and freeze_doc with the file text, and a missing context", async () => {
    const text = `body ${uniq()}\n`;
    expect((await post(freeze.token, { kind: "freeze_body", message: "body edited", context: { task: "t", text } })).status).toBe(201);
    expect((await post(freeze.token, { kind: "freeze_doc", message: `doc ${uniq()}` })).status).toBe(201);
    const r = await rows("freeze_body");
    expect(r.some((x) => JSON.parse(x.context as string).text === text)).toBe(true);
  });

  it("owner, device, web, worker and other service scopes get 403 and nothing is stored", async () => {
    const marker = `freeze_conflict`;
    const before = (await rows(marker)).length;
    for (const scope of ["owner", "device", "web", "worker", "service:enrich", "service:export", "service:import"]) {
      const d = await makeDevice(scope);
      const res = await post(d.token, { kind: marker, message: `from ${scope} ${uniq()}` });
      expect(res.status, scope).toBe(403);
      expect(((await res.json()) as { error: string }).error).toBe("forbidden");
    }
    expect((await post(undefined, { kind: marker, message: "no token" })).status).toBe(401);
    expect((await rows(marker)).length).toBe(before);
  });

  it("another kind gets 422 (negative) and nothing is stored", async () => {
    for (const kind of ["ntfy_failed", "conflict", "freeze", "freeze_", "FREEZE_x", "freeze_a b", "freezer_x", "", 7, null]) {
      const message = `bad kind ${uniq()}`;
      const res = await post(freeze.token, { kind, message });
      expect(res.status, String(kind)).toBe(422);
      expect(((await res.json()) as { error: string }).error).toBe("rejected");
      const { results } = await db.prepare(`SELECT 1 FROM errors WHERE message = ?1`).bind(message).all();
      expect(results).toHaveLength(0);
    }
  });

  it("422 for a bad body, message or JSON; 413 for a huge context", async () => {
    expect((await post(freeze.token, [])).status).toBe(422);
    expect((await post(freeze.token, { kind: "freeze_body" })).status).toBe(422);
    expect((await post(freeze.token, { kind: "freeze_body", message: "" })).status).toBe(422);
    expect((await post(freeze.token, { kind: "freeze_body", message: "x".repeat(2001) })).status).toBe(422);
    const raw = await call("POST", "/v1/errors", { token: freeze.token, headers: { "content-type": "application/json" } });
    expect(raw.status).toBe(422);
    const big = await post(freeze.token, { kind: "freeze_doc", message: "big", context: { text: "x".repeat(200_001) } });
    expect(big.status).toBe(413);
  });

  it("a resend with the same kind and context stores one row (crash safe)", async () => {
    const context = { task: uniq(), op_id: uniq() };
    const first = (await (await post(freeze.token, { kind: "freeze_conflict", message: "m", context })).json()) as { seq: number; stored: boolean };
    const res = await post(freeze.token, { kind: "freeze_conflict", message: "m", context });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ seq: first.seq, stored: false });
    const { results } = await db.prepare(`SELECT 1 FROM errors WHERE context = ?1`).bind(JSON.stringify(context)).all();
    expect(results).toHaveLength(1);
  });

  it("the other routes keep their scopes: freeze cannot read the feed", async () => {
    expect((await call("GET", "/v1/errors", { token: freeze.token })).status).toBe(403);
  });
});
