import { beforeAll, describe, expect, it } from "vitest";
import { FIELDS } from "../src/generated/schema";
import { call, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Task = Record<string, unknown>;
type Page = { tasks: Task[]; next_cursor: string | null; seq: number };

let owner: TestDevice;
const list = async (qs = "", token = owner.token) => {
  const res = await call("GET", `/v1/tasks${qs}`, { token });
  return { res, body: (await res.clone().json()) as Page & { error?: string; message?: string } };
};
const ids = (b: Page) => b.tasks.map((t) => t.id as string);

async function insert(rows: Record<string, unknown>[]) {
  const stmts = rows.map((r) => {
    const cols = Object.keys(r);
    return db
      .prepare(`INSERT INTO tasks(${cols.map((c) => `"${c}"`).join(",")}) VALUES(${cols.map((_, i) => `?${i + 1}`).join(",")})`)
      .bind(...cols.map((c) => r[c]));
  });
  for (let i = 0; i < stmts.length; i += 100) await db.batch(stmts.slice(i, i + 100));
}
const pad = (n: number, w = 4) => String(n).padStart(w, "0");

beforeAll(async () => {
  owner = await makeDevice("owner");
  await call("POST", "/v1/projects", { token: owner.token, body: { id: "proj-a", label: "Project A" } });
  await insert([
    { id: "t-a", name: "Alpha", status: "active", section: "todo", priority: "high", project: "proj-a", "column": "plan", body: "talks about kittens", rev: 1 },
    { id: "t-b", name: "Beta", status: "done", section: "todo", done_when: "all green", rev: 1 },
    { id: "t-c", name: "Gamma", status: "active", section: "idea", next_action: "call Sam", rev: 1 },
    { id: "t-d", name: "Delta 100% sure", status: "active", section: null, body: "snake_case here", rev: 1 },
    { id: "t-e", name: "Epsilon", status: "dropped", section: "idea", project: "proj-a", "column": "ready", rev: 1 },
    { id: "t-gone", name: "Alpha deleted", status: "active", section: "todo", deleted_at: "2026-11-01T00:00:00.000Z", rev: 1 },
    {
      id: "t-shape", name: "Shape", on_deck: 1, private: 1, inbox: 1, delegate: 1, runner: "runner-a",
      checks: '["lint","unit"]', blocked_by: '["01JD7QX3B5M8T0Q7K2M9A1B2C1"]', code: 7, rev: 3, body_rev: 2, body: "# text",
    },
  ]);
});

describe("each filter narrows", () => {
  const names = async (qs: string) => (await list(qs)).body.tasks.map((t) => t.name);

  it("no filter lists every visible task, ordered by id", async () => {
    const { body } = await list();
    expect(ids(body)).toEqual(["t-a", "t-b", "t-c", "t-d", "t-e", "t-shape"]);
  });
  it("status", async () => expect(await names("?status=done")).toEqual(["Beta"]));
  it("section", async () => expect(await names("?section=idea")).toEqual(["Gamma", "Epsilon"]));
  it("column", async () => expect(await names("?column=plan")).toEqual(["Alpha"]));
  it("project", async () => expect(await names("?project=proj-a")).toEqual(["Alpha", "Epsilon"]));
  it("filters combine with AND", async () => {
    expect(await names("?project=proj-a&section=idea")).toEqual(["Epsilon"]);
    expect(await names("?status=active&section=todo")).toEqual(["Alpha"]);
    expect(await names("?status=done&section=idea")).toEqual([]);
  });
  it("q searches name, body, done_when and next_action, ignoring case", async () => {
    expect(await names("?q=alph")).toEqual(["Alpha"]); // name
    expect(await names("?q=KITTENS")).toEqual(["Alpha"]); // body
    expect(await names("?q=all%20green")).toEqual(["Beta"]); // done_when
    expect(await names("?q=call%20sam")).toEqual(["Gamma"]); // next_action
    expect(await names("?q=nothing-matches-this")).toEqual([]);
  });
  it("q combines with a filter", async () => {
    expect(await names("?q=a&section=idea")).toEqual(["Gamma", "Epsilon"].filter((n) => /a/i.test(n as string)));
  });
});

describe("body", () => {
  it("is absent by default and present with fields=name,body", async () => {
    const { body } = await list("?q=kittens");
    expect(body.tasks).toHaveLength(1);
    expect("body" in body.tasks[0]).toBe(false);
    expect("body_rev" in body.tasks[0]).toBe(true);
    const withBody = await list("?q=kittens&fields=name,body");
    expect(withBody.body.tasks[0]).toEqual({ id: "t-a", name: "Alpha", body: "talks about kittens" });
  });

  it("fields picks columns; id is always there; unknown field is 422", async () => {
    const { body } = await list("?fields=name,priority");
    expect(Object.keys(body.tasks[0]).sort()).toEqual(["id", "name", "priority"]);
    for (const qs of ["?fields=name,nope", "?fields=", "?fields=,", "?fields=password"]) {
      expect((await list(qs)).res.status, qs).toBe(422);
    }
    expect((await list("?fields=id")).body.tasks[0]).toEqual({ id: "t-a" });
  });

  it("values come out in the op shape", async () => {
    const t = (await list("?fields=on_deck,private,inbox,delegate,checks,blocked_by,code,rev,body_rev,section,runner")).body.tasks.find((x) => x.id === "t-shape")!;
    expect(t).toEqual({
      id: "t-shape", on_deck: true, private: true, inbox: true, delegate: true, runner: "runner-a",
      checks: ["lint", "unit"], blocked_by: ["01JD7QX3B5M8T0Q7K2M9A1B2C1"], code: 7, rev: 3, body_rev: 2, section: null,
    });
    const plain = (await list("?fields=on_deck,private,inbox,delegate,checks,blocked_by")).body.tasks.find((x) => x.id === "t-a")!;
    expect(plain).toEqual({ id: "t-a", on_deck: false, private: false, inbox: false, delegate: null, checks: [], blocked_by: [] });
  });

  it("the default list has every field except body", async () => {
    const t = (await list()).body.tasks[0];
    expect(Object.keys(t).sort()).toEqual((FIELDS as readonly string[]).filter((f) => f !== "body").sort());
  });
});

describe("paging", () => {
  it("450 tasks, limit 200: 3 pages, no duplicates, same seq on every page", async () => {
    await db.prepare(`DELETE FROM tasks`).run();
    await insert(Array.from({ length: 450 }, (_, i) => ({ id: `p-${pad(i)}`, name: `Paged ${i}`, rev: 1 })));
    await db.prepare(`INSERT INTO changes(entity, entity_id, field, at) VALUES('task', 'x', 'create', 'z')`).run();
    const startSeq = (await db.prepare(`SELECT MAX(seq) AS s FROM changes`).first<{ s: number }>())!.s;

    const seen: string[] = [];
    const seqs: number[] = [];
    const sizes: number[] = [];
    let cursor: string | null = null;
    for (let i = 0; i < 5; i++) {
      const r: { body: Page } = await list(`?limit=200${cursor ? `&cursor=${cursor}` : ""}`);
      seen.push(...ids(r.body));
      seqs.push(r.body.seq);
      sizes.push(r.body.tasks.length);
      if (i === 0) await db.prepare(`INSERT INTO changes(entity, entity_id, field, at) VALUES('task', 'y', 'create', 'z')`).run();
      cursor = r.body.next_cursor;
      if (!cursor) break;
    }
    expect(sizes).toEqual([200, 200, 50]);
    expect(new Set(seen).size).toBe(450);
    expect(seen).toEqual([...seen].sort());
    expect(seqs).toEqual([startSeq, startSeq, startSeq]); // a change that lands during paging is not in seq
  });

  it("the default limit is 200 and an exact fit has no next_cursor", async () => {
    expect((await list()).body.tasks).toHaveLength(200);
    const exact = await list("?limit=450");
    expect(exact.body.tasks).toHaveLength(450);
    expect(exact.body.next_cursor).toBeNull();
    expect((await list("?limit=500")).res.status).toBe(200);
    const one = await list("?limit=1");
    expect(one.body.tasks).toHaveLength(1);
    expect(one.body.next_cursor).not.toBeNull();
  });

  it("filters keep working on later pages", async () => {
    const first = await list("?q=Paged%201&limit=5");
    const second = await list(`?q=Paged%201&limit=5&cursor=${first.body.next_cursor}`);
    const all = [...ids(first.body), ...ids(second.body)];
    expect(new Set(all).size).toBe(10);
    for (const t of [...first.body.tasks, ...second.body.tasks]) expect(t.name).toMatch(/^Paged 1/);
  });
});

describe("search escape, deleted, limits", () => {
  beforeAll(async () => {
    await db.prepare(`DELETE FROM tasks`).run();
    await insert([
      { id: "q-1", name: "100% sure", rev: 1 },
      { id: "q-2", name: "1000 sure", rev: 1 },
      { id: "q-3", name: "snake_case", rev: 1 },
      { id: "q-4", name: "snakeXcase", rev: 1 },
      { id: "q-5", name: "back\\slash", rev: 1 },
      { id: "q-6", name: "backXslash", rev: 1 },
      { id: "q-7", name: "Alpha gone", deleted_at: "2026-11-01T00:00:00.000Z", rev: 1 },
      { id: "q-8", name: "Alpha here", rev: 1 },
    ]);
  });
  const found = async (q: string) => ids((await list(`?q=${encodeURIComponent(q)}`)).body);

  it("% matches literally", async () => {
    expect(await found("100%")).toEqual(["q-1"]); // not "1000 sure"
    expect(await found("%")).toEqual(["q-1"]);
  });
  it("_ matches literally", async () => {
    expect(await found("snake_case")).toEqual(["q-3"]);
    expect(await found("_")).toEqual(["q-3"]);
  });
  it("a backslash matches literally", async () => {
    expect(await found("back\\slash")).toEqual(["q-5"]);
    expect(await found("\\")).toEqual(["q-5"]);
  });
  it("deleted tasks are never listed, not even by search or filter", async () => {
    expect(await found("Alpha")).toEqual(["q-8"]);
    expect(ids((await list()).body)).not.toContain("q-7");
    expect(ids((await list("?fields=deleted_at")).body)).not.toContain("q-7");
  });
  it("limit 501, 0, -1, abc and 1.5 are 422; so are bad cursors", async () => {
    for (const qs of ["?limit=501", "?limit=0", "?limit=-1", "?limit=abc", "?limit=1.5", "?limit="]) {
      const r = await list(qs);
      expect(r.res.status, qs).toBe(422);
      expect(r.body.error).toBe("rejected");
    }
    for (const c of ["nope", btoa("{}"), btoa('{"after_id":1,"seq":0}'), btoa('{"after_id":"a","seq":-1}')]) {
      expect((await list(`?cursor=${encodeURIComponent(c)}`)).res.status, c).toBe(422);
    }
  });
  it("an SQL-looking filter value is only data", async () => {
    expect(ids((await list(`?status=${encodeURIComponent("x' OR 1=1 --")}`)).body)).toEqual([]);
  });
});

describe("scopes", () => {
  it("owner, device, web and service may list; worker and run may not", async () => {
    for (const s of ["owner", "device", "web", "service:calendar"]) {
      const d = await makeDevice(s);
      expect((await call("GET", "/v1/tasks", { token: d.token })).status, s).toBe(200);
    }
    for (const s of ["worker", "run"]) {
      const d = await makeDevice(s);
      expect((await call("GET", "/v1/tasks", { token: d.token })).status, s).toBe(403);
    }
  });
});

describe("GET /tasks/:id", () => {
  beforeAll(async () => {
    await insert([{ id: "d-1", name: "Detail", body: "# full body", code: 11, rev: 2, checks: '["unit"]' }, { id: "d-gone", name: "Gone", deleted_at: "2026-11-01T00:00:00.000Z", rev: 1 }]);
    await db.batch([
      db.prepare(`INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by) VALUES('d-1', 'spec', '', 3, 'abc', 3, '2026-11-02T00:00:00.000Z', 'laptop')`),
      db.prepare(`INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by) VALUES('d-1', 'attach', 'notes.md', 1, 'hello', 5, '2026-11-03T00:00:00.000Z', 'phone')`),
      db.prepare(`INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by) VALUES('d-1', 'plan', '', 1, 'p', 1, '2026-11-04T00:00:00.000Z', 'laptop')`),
    ]);
  });

  it("returns the task with body, a docs index without doc text, and no runs yet", async () => {
    const res = await call("GET", "/v1/tasks/d-1", { token: owner.token });
    expect(res.status).toBe(200);
    const b = (await res.json()) as { task: Task; docs: Task[]; runs: unknown[] };
    expect(b.task).toMatchObject({ id: "d-1", name: "Detail", body: "# full body", code: 11, rev: 2, checks: ["unit"], on_deck: false });
    expect(Object.keys(b.task).sort()).toEqual([...FIELDS].sort());
    expect(b.docs).toEqual([
      { kind: "attach", name: "notes.md", rev: 1, size: 5, updated: "2026-11-03T00:00:00.000Z", updated_by: "phone" },
      { kind: "plan", name: "", rev: 1, size: 1, updated: "2026-11-04T00:00:00.000Z", updated_by: "laptop" },
      { kind: "spec", name: "", rev: 3, size: 3, updated: "2026-11-02T00:00:00.000Z", updated_by: "laptop" },
    ]);
    expect(JSON.stringify(b.docs)).not.toContain("hello");
    expect(b.runs).toEqual([]);
  });

  it("unknown and deleted tasks are 404", async () => {
    for (const id of ["nope", "d-gone"]) {
      const res = await call("GET", `/v1/tasks/${id}`, { token: owner.token });
      expect(res.status, id).toBe(404);
      expect(((await res.json()) as { error: string }).error).toBe("not_found");
    }
  });

  it("service scope may list but not read one task", async () => {
    const svc = await makeDevice("service:calendar");
    expect((await call("GET", "/v1/tasks/d-1", { token: svc.token })).status).toBe(403);
    const web = await makeDevice("web");
    expect((await call("GET", "/v1/tasks/d-1", { token: web.token })).status).toBe(200);
  });

  it("returns phase on runs summary (default 'run' and persisted recovery phases)", async () => {
    await insert([{ id: "d-runs", name: "With runs", rev: 1 }]);
    await db.batch([
      db.prepare(`INSERT INTO runs(id, task_id, op_id, state) VALUES('01TR0001', 'd-runs', 'op-tr-1', 'review')`),
      db.prepare(`INSERT INTO runs(id, task_id, op_id, state, phase) VALUES('01TR0002', 'd-runs', 'op-tr-2', 'queued', 'split')`),
    ]);
    const res = await call("GET", "/v1/tasks/d-runs", { token: owner.token });
    expect(res.status).toBe(200);
    const b = (await res.json()) as { runs: Array<Record<string, unknown>> };
    expect(b.runs).toHaveLength(2);
    expect(b.runs[0]).toMatchObject({ id: "01TR0002", state: "queued", phase: "split" });
    expect(b.runs[1]).toMatchObject({ id: "01TR0001", state: "review", phase: "run" });
  });
});
