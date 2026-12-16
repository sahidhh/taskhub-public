import { beforeAll, describe, expect, it } from "vitest";
import { call, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Change = { seq: number; entity: string; entity_id: string; field: string; old: string | null; new: string | null; actor: string; op_id: string | null };
type Feed = { changes: Change[]; next_since: number; error?: string };
let owner: TestDevice;
const feed = async (qs = "", token = owner.token) => {
  const res = await call("GET", `/v1/changes${qs}`, { token });
  return { res, body: (await res.clone().json()) as Feed };
};
const maxSeq = async () => (await db.prepare(`SELECT COALESCE(MAX(seq), 0) AS s FROM changes`).first<{ s: number }>())!.s;

beforeAll(async () => {
  owner = await makeDevice("owner");
  await db.prepare(`DELETE FROM changes`).run();
});

async function writes(n: number, tag: string) {
  // real writes through /ops: create, then n-1 sets
  const ulid = () => Array.from(crypto.getRandomValues(new Uint8Array(26)), (x, i) => "0123456789ABCDEFGHJKMNPQRSTVWXYZ"[i === 0 ? x % 8 : x % 32]).join("");
  const task = ulid();
  const at = "2026-11-11T09:02:11.120Z";
  const ops: unknown[] = [{ op_id: ulid(), kind: "create", task, fields: { name: tag }, client_at: at, schema: 1 }];
  const vals = ["high", "med", "low", "high", "med", "low"];
  for (let i = 1; i < n; i++) {
    ops.push({ op_id: ulid(), kind: "set", task, field: "priority", old: i === 1 ? null : vals[i - 2], new: vals[i - 1], client_at: at, schema: 1 });
  }
  const res = await call("POST", "/v1/ops", { token: owner.token, body: { ops } });
  const { answers } = (await res.json()) as { answers: { status: string }[] };
  expect(answers.every((a) => a.status === "ok")).toBe(true);
  return task;
}

describe("since", () => {
  it("5 writes: since=0 returns 5 rows in seq order; since=<3rd seq> returns 2", async () => {
    const task = await writes(5, "feed");
    const all = await feed("?since=0");
    expect(all.res.status).toBe(200);
    expect(all.body.changes).toHaveLength(5);
    const seqs = all.body.changes.map((c) => c.seq);
    expect(seqs).toEqual([...seqs].sort((a, b) => a - b));
    expect(new Set(seqs).size).toBe(5);
    expect(all.body.changes.map((c) => c.field)).toEqual(["create", "priority", "priority", "priority", "priority"]);
    expect(all.body.changes.every((c) => c.entity === "task" && c.entity_id === task && c.actor === owner.id)).toBe(true);
    expect(all.body.next_since).toBe(seqs[4]);

    const tail = await feed(`?since=${seqs[2]}`);
    expect(tail.body.changes.map((c) => c.seq)).toEqual([seqs[3], seqs[4]]);
    expect(tail.body.next_since).toBe(seqs[4]);
  });

  it("no since means 0; a row has all its columns", async () => {
    const { body } = await feed();
    expect(body.changes).toHaveLength(5);
    expect(Object.keys(body.changes[0]).sort()).toEqual(
      ["actor", "at", "client_at", "entity", "entity_id", "field", "new", "old", "op_id", "seq"].sort(),
    );
    expect(body.changes[1]).toMatchObject({ field: "priority", old: null, new: "high" });
  });

  it("at the end of the feed it is empty and next_since stays", async () => {
    const end = await maxSeq();
    const { body } = await feed(`?since=${end}`);
    expect(body).toEqual({ changes: [], next_since: end });
    const beyond = await feed(`?since=${end + 100}`);
    expect(beyond.body).toEqual({ changes: [], next_since: end + 100 });
  });

  it("a new write shows up after the cursor", async () => {
    const before = await maxSeq();
    await writes(2, "later");
    const { body } = await feed(`?since=${before}`);
    expect(body.changes.map((c) => c.field)).toEqual(["create", "priority"]);
  });
});

describe("paging", () => {
  it("limit=2 walks every row with no gap and no duplicate", async () => {
    const total = (await db.prepare(`SELECT COUNT(*) AS c FROM changes`).first<{ c: number }>())!.c;
    expect(total).toBeGreaterThanOrEqual(7);
    const seen: number[] = [];
    let since = 0;
    for (let guard = 0; guard < 20; guard++) {
      const { body } = await feed(`?since=${since}&limit=2`);
      if (body.changes.length === 0) break;
      expect(body.changes.length).toBeLessThanOrEqual(2);
      seen.push(...body.changes.map((c) => c.seq));
      since = body.next_since;
    }
    const all = (await db.prepare(`SELECT seq FROM changes ORDER BY seq`).all<{ seq: number }>()).results.map((r) => r.seq);
    expect(seen).toEqual(all);
  });

  it("default limit is 200, max is 1000", async () => {
    await db.prepare(`DELETE FROM changes`).run();
    const stmts = Array.from({ length: 1100 }, (_, i) =>
      db.prepare(`INSERT INTO changes(entity, entity_id, field, at) VALUES('task', ?1, 'name', 'z')`).bind(`bulk-${i}`),
    );
    for (let i = 0; i < stmts.length; i += 100) await db.batch(stmts.slice(i, i + 100));
    expect((await feed()).body.changes).toHaveLength(200);
    expect((await feed("?limit=1000")).body.changes).toHaveLength(1000);
    const last = await feed("?limit=1000");
    expect((await feed(`?since=${last.body.next_since}&limit=1000`)).body.changes).toHaveLength(100);
  });
});

describe("negatives and scopes", () => {
  it("limit 1001, 0, -1, abc and 1.5 are 422; so are bad since values", async () => {
    for (const qs of ["?limit=1001", "?limit=0", "?limit=-1", "?limit=abc", "?limit=1.5", "?limit=", "?since=-1", "?since=abc", "?since=1.5", "?since="]) {
      const r = await feed(qs);
      expect(r.res.status, qs).toBe(422);
      expect(r.body.error).toBe("rejected");
    }
  });

  it("worker and run scopes get 403; no token gets 401", async () => {
    for (const s of ["worker", "run"]) {
      const d = await makeDevice(s);
      expect((await call("GET", "/v1/changes", { token: d.token })).status, s).toBe(403);
    }
    expect((await call("GET", "/v1/changes")).status).toBe(401);
  });

  it("owner, device, web and service may read it", async () => {
    for (const s of ["owner", "device", "web", "service:calendar"]) {
      const d = await makeDevice(s);
      expect((await call("GET", "/v1/changes", { token: d.token })).status, s).toBe(200);
    }
  });
});
