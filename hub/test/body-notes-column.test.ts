import { beforeAll, describe, expect, it } from "vitest";
import { call, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Obj = Record<string, unknown>;
let owner: TestDevice;
let device: TestDevice;
let n = 0;

async function seed(fields: Obj = {}) {
  const t: Obj = { id: `bn-${++n}`, name: "seeded", rev: 1, body: "", body_rev: 0, ...fields };
  const cols = Object.keys(t);
  await db
    .prepare(`INSERT INTO tasks(${cols.map((c) => `"${c}"`).join(",")}) VALUES(${cols.map((_, i) => `?${i + 1}`).join(",")})`)
    .bind(...cols.map((c) => t[c]))
    .run();
  return t.id as string;
}
const row = async (id: string) => (await db.prepare(`SELECT * FROM tasks WHERE id = ?1`).bind(id).first<Obj>())!;
const changesOf = async (id: string) =>
  (await db.prepare(`SELECT field, old, new, actor, op_id FROM changes WHERE entity_id = ?1 ORDER BY seq`).bind(id).all<Obj>()).results;
const putBody = (id: string, base_rev: unknown, text: unknown, token = device.token) =>
  call("PUT", `/v1/tasks/${id}/body`, { token, body: { base_rev, text } });
const note = (id: string, text: unknown, op_id: unknown = `note-${crypto.randomUUID()}`, token = device.token) =>
  call("POST", `/v1/tasks/${id}/notes`, { token, body: { text, op_id } });
const errOf = async (res: Response) => (await res.json()) as { error: string; message: string; current?: Obj };

beforeAll(async () => {
  owner = await makeDevice("owner");
  device = await makeDevice("device");
});

describe("body CAS", () => {
  it("current base_rev -> 200, body_rev +1, rev +1, change row with old and new", async () => {
    const id = await seed({ body: "old text", body_rev: 4, rev: 7 });
    const res = await putBody(id, 4, "new text");
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ body_rev: 5, rev: 8 });
    expect(await row(id)).toMatchObject({ body: "new text", body_rev: 5, rev: 8 });
    expect(await changesOf(id)).toEqual([{ field: "body", old: "old text", new: "new text", actor: device.id, op_id: null }]);
  });

  it("stale base_rev -> 409 conflict with the current text and body_rev; nothing changes", async () => {
    const id = await seed({ body: "hub text", body_rev: 3 });
    const res = await putBody(id, 2, "mine");
    expect(res.status).toBe(409);
    const e = await errOf(res);
    expect(e.error).toBe("conflict");
    expect(e.current).toEqual({ text: "hub text", body_rev: 3 });
    expect(await row(id)).toMatchObject({ body: "hub text", body_rev: 3, rev: 1 });
    expect(await changesOf(id)).toHaveLength(0);
  });

  it("a second save with the old base_rev conflicts", async () => {
    const id = await seed();
    expect((await putBody(id, 0, "one")).status).toBe(200);
    const again = await putBody(id, 0, "two");
    expect(again.status).toBe(409);
    expect((await errOf(again)).current).toEqual({ text: "one", body_rev: 1 });
  });

  it("2 concurrent saves with one base_rev: one 200, one 409, one change row", async () => {
    const id = await seed({ body_rev: 0 });
    const [a, b] = await Promise.all([putBody(id, 0, "A"), putBody(id, 0, "B")]);
    expect([a.status, b.status].sort()).toEqual([200, 409]);
    expect(await changesOf(id)).toHaveLength(1);
    expect((await row(id)).body_rev).toBe(1);
  });

  it("limits: 64 KB fits, one more byte is 413; bytes not characters", async () => {
    const id = await seed();
    expect((await putBody(id, 0, "x".repeat(65536))).status).toBe(200);
    const over = await putBody(id, 1, "x".repeat(65537));
    expect(over.status).toBe(413);
    expect((await errOf(over)).error).toBe("too_large");
    expect((await putBody(id, 1, "€".repeat(21846))).status).toBe(413); // 65538 bytes
    expect((await row(id)).body_rev).toBe(1);
  });

  it("bad input is 422; unknown and deleted tasks are 404", async () => {
    const id = await seed();
    for (const [rev, text] of [[-1, "x"], [1.5, "x"], ["0", "x"], [undefined, "x"], [0, 5], [0, undefined]]) {
      expect((await putBody(id, rev, text)).status, JSON.stringify([rev, text])).toBe(422);
    }
    expect((await call("PUT", `/v1/tasks/${id}/body`, { token: device.token })).status).toBe(422);
    expect((await putBody("nope", 0, "x")).status).toBe(404);
    const gone = await seed({ deleted_at: "2026-11-01T00:00:00.000Z" });
    expect((await putBody(gone, 0, "x")).status).toBe(404);
    expect((await row(gone)).body).toBe("");
  });

  it("owner and web may save; worker and run may not", async () => {
    const id = await seed();
    const web = await makeDevice("web");
    expect((await putBody(id, 0, "a", owner.token)).status).toBe(200);
    expect((await putBody(id, 1, "b", web.token)).status).toBe(200);
    for (const s of ["worker", "run", "service:export"]) {
      const d = await makeDevice(s);
      expect((await putBody(id, 2, "c", d.token)).status, s).toBe(403);
    }
  });
});

describe("notes", () => {
  it("append as tf note does: no blank line on an empty body, a blank line before the text otherwise", async () => {
    const id = await seed({ body: "" });
    const r1 = await note(id, "first");
    expect(r1.status).toBe(200);
    expect((await row(id)).body).toBe("first\n");
    await note(id, "second");
    expect((await row(id)).body).toBe("first\n\nsecond\n");
    const id2 = await seed({ body: "# Title\n\nSome text\n\n\n" });
    await note(id2, "added");
    expect((await row(id2)).body).toBe("# Title\n\nSome text\n\nadded\n");
    const blank = await seed({ body: "  \n\n" });
    await note(blank, "x");
    expect((await row(blank)).body).toBe("x\n");
  });

  it("a note bumps rev and body_rev, logs a change row, and replies with them", async () => {
    const id = await seed({ body: "b", body_rev: 2, rev: 5 });
    const op = `note-${crypto.randomUUID()}`;
    const res = await note(id, "hello", op);
    expect(await res.json()).toEqual({ body_rev: 3, rev: 6 });
    expect(await changesOf(id)).toEqual([{ field: "note", old: null, new: "hello", actor: device.id, op_id: op }]);
  });

  it("a note makes an older body_rev conflict, so the editor cannot drop it", async () => {
    const id = await seed({ body: "text", body_rev: 0 });
    await note(id, "important");
    const res = await putBody(id, 0, "edited without the note");
    expect(res.status).toBe(409);
    expect(((await errOf(res)).current as Obj).text).toContain("important");
  });

  it("2 concurrent notes both land", async () => {
    const id = await seed({ body: "start" });
    const [a, b] = await Promise.all([note(id, "note A"), note(id, "note B")]);
    expect([a.status, b.status]).toEqual([200, 200]);
    const body = (await row(id)).body as string;
    expect(body).toContain("note A");
    expect(body).toContain("note B");
    expect(body.startsWith("start\n\n")).toBe(true);
    expect(await changesOf(id)).toHaveLength(2);
    expect(await row(id)).toMatchObject({ body_rev: 2, rev: 3 });
  });

  it("a replayed op_id appends once and returns the first answer", async () => {
    const id = await seed({ body: "" });
    const op = `note-${crypto.randomUUID()}`;
    const first = await note(id, "once", op);
    const firstBody = await first.json();
    await note(id, "other text", `note-${crypto.randomUUID()}`);
    const again = await note(id, "once", op);
    expect(again.status).toBe(200);
    expect(await again.json()).toEqual(firstBody);
    expect((await row(id)).body).toBe("once\n\nother text\n");
    expect((await changesOf(id)).filter((c) => c.op_id === op)).toHaveLength(1);
  });

  it("the same op_id with different text still appends once", async () => {
    const id = await seed();
    const op = `note-${crypto.randomUUID()}`;
    await note(id, "A", op);
    await note(id, "B", op);
    expect((await row(id)).body).toBe("A\n");
  });
});

describe("note limits", () => {
  it("8 KB fits; 8 KB + 1 is 413 and writes nothing", async () => {
    const id = await seed();
    expect((await note(id, "n".repeat(8192))).status).toBe(200);
    const before = await row(id);
    const op = `note-${crypto.randomUUID()}`;
    const over = await note(id, "n".repeat(8193), op);
    expect(over.status).toBe(413);
    expect((await errOf(over)).error).toBe("too_large");
    expect(await row(id)).toEqual(before);
    expect((await db.prepare(`SELECT COUNT(*) AS c FROM outbox_receipts WHERE op_id = ?1`).bind(op).first<Obj>())!.c).toBe(0);
  });

  it("bytes, not characters", async () => {
    const id = await seed();
    expect((await note(id, "€".repeat(2731))).status).toBe(413); // 8193 bytes
    expect((await note(id, "€".repeat(2730))).status).toBe(200); // 8190 bytes
  });

  it("a note that would pass 64 KB is 413, the body is unchanged, and a replay stays 413", async () => {
    const id = await seed({ body: "b".repeat(65536 - 5), body_rev: 3, rev: 2 });
    const before = await row(id);
    const op = `note-${crypto.randomUUID()}`;
    const res = await note(id, "too long", op);
    expect(res.status).toBe(413);
    expect(await row(id)).toEqual(before);
    expect(await changesOf(id)).toHaveLength(0);
    expect((await note(id, "too long", op)).status).toBe(413);
    // one that fits exactly is accepted: body + "\n\n" + text + "\n" = 65536 bytes
    const fits = await seed({ body: "b".repeat(65536 - 6), rev: 2 });
    expect((await note(fits, "abc")).status).toBe(200);
    expect(((await row(fits)).body as string).length).toBe(65536);
    expect((await note(fits, "x")).status).toBe(413);
  });

  it("bad input is 422; unknown and deleted tasks are 404", async () => {
    const id = await seed();
    for (const [text, op] of [["", "k1"], ["   ", "k2"], [5, "k3"], ["x", ""], ["x", "bad key!"], ["x", 5], ["x", "a".repeat(129)]]) {
      expect((await note(id, text, op)).status, JSON.stringify([text, op])).toBe(422);
    }
    expect((await call("POST", `/v1/tasks/${id}/notes`, { token: device.token, body: { text: "x" } })).status).toBe(422);
    expect((await note("nope", "x")).status).toBe(404);
    const gone = await seed({ deleted_at: "2026-11-01T00:00:00.000Z" });
    const op = `note-${crypto.randomUUID()}`;
    expect((await note(gone, "x", op)).status).toBe(404);
    expect((await row(gone)).body).toBe("");
    expect((await note(gone, "x", op)).status).toBe(404); // the receipt keeps the first answer
  });

  it("owner and web may add notes; a worker may not; run and service may not", async () => {
    const id = await seed();
    const web = await makeDevice("web");
    expect((await note(id, "o", undefined, owner.token)).status).toBe(200);
    expect((await note(id, "w", undefined, web.token)).status).toBe(200);
    for (const s of ["worker", "run", "service:export"]) {
      const d = await makeDevice(s);
      expect((await note(id, "x", undefined, d.token)).status, s).toBe(403);
    }
    expect((await row(id)).body).toBe("o\n\nw\n");
  });
});

describe("column moves", () => {
  const move = (id: string, to: unknown, token = device.token) => call("POST", `/v1/tasks/${id}/column`, { token, body: { to } });

  it("idea -> spec -> plan on a delegated task, with change rows and rev bumps", async () => {
    const id = await seed({ delegate: 1, rev: 1 });
    const r0 = await move(id, "idea");
    expect(await r0.json()).toEqual({ column: "idea", rev: 2 });
    expect(await (await move(id, "spec")).json()).toEqual({ column: "spec", rev: 3 });
    expect(await (await move(id, "plan")).json()).toEqual({ column: "plan", rev: 4 });
    expect(await changesOf(id)).toEqual([
      { field: "column", old: null, new: "idea", actor: device.id, op_id: null },
      { field: "column", old: "idea", new: "spec", actor: device.id, op_id: null },
      { field: "column", old: "spec", new: "plan", actor: device.id, op_id: null },
    ]);
    expect((await move(id, "idea")).status).toBe(200); // back is fine
  });

  it("moving to the column it is in is a 200 no-op: no new row, no rev bump", async () => {
    const id = await seed({ delegate: 1, column: "spec", rev: 3 });
    const res = await move(id, "spec");
    expect(await res.json()).toEqual({ column: "spec", rev: 3 });
    expect(await changesOf(id)).toHaveLength(0);
  });

  it("run, review and done are refused with 422 and the task stays put", async () => {
    const id = await seed({ delegate: 1, column: "plan", rev: 2 });
    for (const to of ["run", "review", "done"]) {
      const res = await move(id, to);
      expect(res.status, to).toBe(422);
      expect((await errOf(res)).error).toBe("rejected");
    }
    expect(await row(id)).toMatchObject({ column: "plan", rev: 2 });
    expect(await changesOf(id)).toHaveLength(0);
  });

  it("ready is 422 not_ready until the ready check exists", async () => {
    const id = await seed({ delegate: 1, column: "plan" });
    const res = await move(id, "ready");
    expect(res.status).toBe(422);
    expect((await errOf(res)).error).toBe("not_ready");
    expect((await row(id)).column).toBe("plan");
  });

  it("a plain task (no delegate) has no column: 422, nothing changes", async () => {
    const id = await seed({ rev: 1 });
    const res = await move(id, "spec");
    expect(res.status).toBe(422);
    expect((await errOf(res)).message).toContain("delegate");
    expect(await row(id)).toMatchObject({ column: null, rev: 1 });
    expect(await changesOf(id)).toHaveLength(0);
  });

  it("bad `to` is 422; unknown and deleted tasks are 404", async () => {
    const id = await seed({ delegate: 1 });
    for (const to of ["nowhere", "", 5, null, undefined, "IDEA"]) {
      expect((await move(id, to)).status, String(to)).toBe(422);
    }
    expect((await call("POST", `/v1/tasks/${id}/column`, { token: device.token })).status).toBe(422);
    expect((await move("nope", "spec")).status).toBe(404);
    const gone = await seed({ delegate: 1, deleted_at: "2026-11-01T00:00:00.000Z" });
    expect((await move(gone, "spec")).status).toBe(404);
  });

  it("owner, device and web may move; worker, run and service may not", async () => {
    const id = await seed({ delegate: 1 });
    const web = await makeDevice("web");
    expect((await move(id, "idea", owner.token)).status).toBe(200);
    expect((await move(id, "spec", web.token)).status).toBe(200);
    for (const s of ["worker", "run", "service:export"]) {
      const d = await makeDevice(s);
      expect((await move(id, "plan", d.token)).status, s).toBe(403);
    }
  });

  it("2 concurrent moves to different columns: both are 200, the last one wins, 2 rows", async () => {
    const id = await seed({ delegate: 1, column: "idea", rev: 1 });
    const [a, b] = await Promise.all([move(id, "spec"), move(id, "plan")]);
    expect([a.status, b.status]).toEqual([200, 200]);
    expect((await row(id)).rev).toBe(3);
    expect(await changesOf(id)).toHaveLength(2);
  });
});
