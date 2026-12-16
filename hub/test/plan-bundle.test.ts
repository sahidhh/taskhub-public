import { beforeAll, describe, expect, it } from "vitest";
import { runCron } from "../src/cron";
import { ulid } from "../src/ulid";
import { call, makeDevice, testEnv, type TestDevice } from "./helpers";
import keyLikeVectors from "../../schema/vectors/key_like.json";

const db = testEnv.DB;
let owner: TestDevice;
let n = 0;

async function seed() {
  const id = `pb-${++n}`;
  await db.prepare(`INSERT INTO tasks(id, name, rev) VALUES(?1, 'seeded', 1)`).bind(id).run();
  return id;
}
const PLAN = "# Plan\n\n- S1 - hello (T001)\n";
const TASK = "---\nid: T001\nrequirements: [REQ-F001, REQ-F007]\n---\n# Task\nbody\n";
const FILES = [
  { name: "PLAN.md", text: PLAN },
  { name: "tasks/T001-x.md", text: TASK },
];
// A lone PLAN.md must hold a step, and the step must not name a task file that is missing.
const PLAN_ONLY = { name: "PLAN.md", text: "- S1 - hello" + "\n" };
const put = (id: string, body: unknown, who = owner) =>
  call("PUT", `/v1/tasks/${id}/plan-bundle`, { token: who.token, body });
const get = (id: string, q = "", who = owner) => call("GET", `/v1/tasks/${id}/plan-bundle${q}`, { token: who.token });

beforeAll(async () => {
  owner = await makeDevice("owner");
});

describe("plan-bundle tier3 push", () => {
  it("PUT base_rev 0 stores 2 files and returns rev 1 with the parsed step", async () => {
    const id = await seed();
    const res = await put(id, { base_rev: 0, layout: "tier3", files: FILES });
    expect(res.status).toBe(200);
    const body = (await res.json()) as Record<string, unknown>;
    expect(body).toMatchObject({
      rev: 1,
      layout: "tier3",
      steps: [{ n: 1, title: "hello", files: ["tasks/T001-x.md"], gate: null, model: null, requirements: ["REQ-F001", "REQ-F007"] }],
    });
  });

  it("GET returns both files byte-equal at rev 1; no bundle is 404 not_found", async () => {
    const id = await seed();
    await put(id, { base_rev: 0, layout: "tier3", files: FILES });
    const res = await get(id);
    expect(res.status).toBe(200);
    const body = (await res.json()) as { rev: number; files: { name: string; text: string }[] };
    expect(body.rev).toBe(1);
    expect(body.files.map((f) => [f.name, f.text])).toEqual([
      ["PLAN.md", PLAN],
      ["tasks/T001-x.md", TASK],
    ]);
    expect((await get(id, "?rev=2")).status).toBe(404);
    const none = await get(await seed());
    expect(none.status).toBe(404);
    expect(await none.json()).toMatchObject({ error: "not_found" });
  });

  it("layout tier4 is 422 rejected", async () => {
    const id = await seed();
    const res = await put(id, { base_rev: 0, layout: "tier4", files: FILES });
    expect(res.status).toBe(422);
    expect(await res.json()).toMatchObject({ error: "rejected" });
    expect((await get(id)).status).toBe(404);
  });
});

describe("fix round", () => {
  it("two pushes at base_rev 0: the second is conflict and GET shows the winner", async () => {
    const id = await seed();
    const other = [{ name: "PLAN.md", text: "- S1 - other\n" }];
    const a = await put(id, { base_rev: 0, layout: "tier3", files: FILES });
    expect(a.status).toBe(200);
    const b = await put(id, { base_rev: 0, layout: "tier3", files: other });
    expect(b.status).toBe(409);
    expect(await b.json()).toMatchObject({ error: "conflict" });
    const got = (await (await get(id)).json()) as { files: { name: string }[] };
    expect(got.files.map((f) => f.name)).toEqual(["PLAN.md", "tasks/T001-x.md"]);
  });
});

describe("fix round 2", () => {
  it("a ~180 KB bundle of 3 files does not crash the hash", async () => {
    const id = await seed();
    const pad = "word ".repeat(12_000) + "\n";
    const big = [{ name: "PLAN.md", text: PLAN + pad }, { name: "tasks/T001-x.md", text: TASK + pad }, { name: "notes.md", text: pad }];
    const res = await put(id, { base_rev: 0, layout: "tier3", files: big });
    expect(res.status).toBe(200);
    const body = (await res.json()) as { rev: number; sha256: string };
    expect(body.rev).toBe(1);
    expect(body.sha256).toMatch(/^[0-9a-f]{64}$/);
    const rows = await db.prepare(`SELECT count(*) c FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND rev = 1`).bind(id).first<{ c: number }>();
    expect(rows!.c).toBe(3);
  });

  it("sha256 uses the spec canonical form name\0size\0text\0, names sorted", async () => {
    const id = await seed();
    const res = await put(id, { base_rev: 0, layout: "tier3", files: [FILES[1], FILES[0]] });
    expect(res.status).toBe(200);
    const body = (await res.json()) as { sha256: string };
    const e = new TextEncoder();
    const sorted = [...FILES].sort((x, y) => (x.name < y.name ? -1 : 1));
    const parts = sorted.map((f) => `${f.name}\u0000${e.encode(f.text).length}\u0000${f.text}\u0000`).join("");
    const d = await crypto.subtle.digest("SHA-256", e.encode(parts));
    const want = [...new Uint8Array(d)].map((b) => b.toString(16).padStart(2, "0")).join("");
    expect(body.sha256).toBe(want);
  });

  it("duplicate names are 422 rejected", async () => {
    const id = await seed();
    const res = await put(id, { base_rev: 0, layout: "tier3", files: [...FILES, PLAN_ONLY] });
    expect(res.status).toBe(422);
    expect(await res.json()).toMatchObject({ error: "rejected", current: { problems: [{ code: "bad_name" }] } });
  });

  it("the empty name is 422 rejected", async () => {
    const id = await seed();
    const res = await put(id, { base_rev: 0, layout: "tier3", files: [...FILES, { name: "", text: "legacy" }] });
    expect(res.status).toBe(422);
    expect(await res.json()).toMatchObject({ error: "rejected", current: { problems: [{ code: "bad_name" }] } });
  });
});

describe("fix round 3 (guards)", () => {
  const docs = async (id: string) =>
    (await db.prepare(`SELECT name, rev FROM task_docs WHERE task_id = ?1 AND kind = 'plan' ORDER BY name`).bind(id).all()).results;

  it("a second push replaces the rev-1 rows", async () => {
    const id = await seed();
    await put(id, { base_rev: 0, layout: "tier3", files: FILES });
    const res = await put(id, { base_rev: 1, layout: "tier3", files: [{ name: "PLAN.md", text: "- S1 - two\n" }] });
    expect(res.status).toBe(200);
    expect(await res.json()).toMatchObject({ rev: 2 });
    expect(await docs(id)).toEqual([{ name: "PLAN.md", rev: 2 }]);
  });

  it("a stale base_rev is 409 conflict and keeps the old files", async () => {
    const id = await seed();
    await put(id, { base_rev: 0, layout: "tier3", files: FILES });
    const res = await put(id, { base_rev: 5, layout: "tier3", files: FILES });
    expect(res.status).toBe(409);
    expect(await docs(id)).toHaveLength(2);
  });

  it("an active run makes the push 409 conflict", async () => {
    const id = await seed();
    await put(id, { base_rev: 0, layout: "tier3", files: FILES });
    await db
      .prepare(
        `INSERT INTO runs(id, task_id, op_id, state, runner, agent, model, project, attempt, queued_at, day_cap, refused_by)
         VALUES(?1, ?2, ?1, 'running', 'runner-a', 'a', 'm', 'p', 1, 1, 50, '[]')`,
      )
      .bind(`run-${id}`, id)
      .run();
    const res = await put(id, { base_rev: 1, layout: "tier3", files: FILES });
    expect(res.status).toBe(409);
    expect(await docs(id)).toHaveLength(2);
  });
});

describe("fix round 4 (orphans)", () => {
  const headCount = async (id: string) =>
    (await db.prepare(`SELECT count(*) c FROM plan_bundles WHERE task_id = ?1`).bind(id).first<{ c: number }>())!.c;

  it("the cron purge of a deleted task removes its plan_bundles row", async () => {
    const id = await seed();
    await put(id, { base_rev: 0, layout: "tier3", files: FILES });
    const old = new Date(Date.now() - 40 * 86_400_000).toISOString();
    await db.prepare(`UPDATE tasks SET deleted_at = ?2 WHERE id = ?1`).bind(id, old).run();
    await runCron(testEnv, Date.now());
    expect(await headCount(id)).toBe(0);
  });

  it("import prune removes plan_bundles rows", async () => {
    const id = await seed();
    await put(id, { base_rev: 0, layout: "tier3", files: FILES });
    const imp = await makeDevice("service:import");
    const mode = (m: string) => db.prepare(`UPDATE meta SET value = ?1 WHERE "key" = 'mode'`).bind(m).run();
    await mode("shadow");
    const res = await call("POST", "/v1/import", { token: imp.token, body: { prune_keep: ["01KEEP00000000000000000000"] } });
    await mode("live");
    expect(res.status).toBe(200);
    expect(await headCount(id)).toBe(0);
  });
});

// Ready, run start and the run bundle route. A ready task has a spec doc and a bundle, no plan doc.
async function seedReady() {
  await db
    .prepare(
      `INSERT OR IGNORE INTO projects(id, label, repo, default_runner, runner_config, checks, limits)
       VALUES('pbp', 'pbp', 'git@example.com:x/y.git', 'runner-a', ?1, '{}', '{"runs_per_day":50}')`,
    )
    .bind(JSON.stringify({ "runner-a": { agent: "agent-a", model: "sonnet" } }))
    .run();
  const id = `pbr-${++n}`;
  await db
    .prepare(`INSERT INTO tasks(id, code, name, delegate, project, private, done_when, "column", checks, rev) VALUES(?1, ?2, 'Bundle task', 1, 'pbp', 0, 'it works', 'plan', '[]', 3)`)
    .bind(id, 7000 + n)
    .run();
  await db
    .prepare(`INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by) VALUES(?1, 'spec', '', 1, 'Build it.', 9, '2026-11-02T00:00:00.000Z', 'laptop')`)
    .bind(id)
    .run();
  return id;
}
const toReady = (id: string, who = owner) => call("POST", `/v1/tasks/${id}/column`, { token: who.token, body: { to: "ready" } });

describe("plan-bundle ready and run start", () => {
  it("after a push the column move to ready succeeds; no bundle is 422 no_plan", async () => {
    const id = await seedReady();
    const none = await toReady(id);
    expect(none.status).toBe(422);
    expect(await none.json()).toMatchObject({ reasons: ["no_plan"] });
    expect((await put(id, { base_rev: 0, layout: "tier3", files: FILES })).status).toBe(200);
    const res = await toReady(id);
    expect(res.status).toBe(200);
    expect(await res.json()).toMatchObject({ column: "ready" });
  });
});

describe("plan-bundle run start", () => {
  it("run start pins the bundle in snapshot.plan and makes checkpoints from the steps", async () => {
    const id = await seedReady();
    const pushed = (await (await put(id, { base_rev: 0, layout: "tier3", files: FILES })).json()) as { sha256: string };
    const res = await call("POST", `/v1/tasks/${id}/runs`, { token: owner.token, body: { op_id: ulid() } });
    expect(res.status).toBe(200);
    const run = ((await res.json()) as { run: { snapshot: { plan: unknown; spec: unknown }; checkpoints: { n: number; title: string }[] } }).run;
    expect(run.snapshot.plan).toEqual({
      bundle: {
        rev: 1,
        layout: "tier3",
        spec_path: null,
        sha256: pushed.sha256,
        steps: [{ n: 1, title: "hello", files: ["tasks/T001-x.md"], gate: null, model: null, requirements: ["REQ-F001", "REQ-F007"] }],
      },
    });
    expect(run.snapshot.spec).toMatchObject({ text: "Build it." });
    expect(run.checkpoints).toMatchObject([{ n: 1, title: "hello" }]);
  });
});

describe("plan-bundle run route", () => {
  it("GET /v1/runs/:id/bundle: worker + right epoch gets rev 1; wrong epoch is stale_epoch; owner is forbidden", async () => {
    const worker = await makeDevice("worker");
    const id = await seedReady();
    await put(id, { base_rev: 0, layout: "tier3", files: FILES });
    const started = (await (await call("POST", `/v1/tasks/${id}/runs`, { token: owner.token, body: { op_id: ulid() } })).json()) as { run: { id: string } };
    const rid = started.run.id;
    await db.prepare(`UPDATE runs SET state = 'running', epoch = 2, worker = 'box' WHERE id = ?1`).bind(rid).run();
    const getRun = (q: string, who: TestDevice) => call("GET", `/v1/runs/${rid}/bundle${q}`, { token: who.token });

    const ok = await getRun("?epoch=2&worker=box", worker);
    expect(ok.status).toBe(200);
    const body = (await ok.json()) as { rev: number; files: { name: string; text: string }[] };
    expect(body.rev).toBe(1);
    expect(body.files.map((f) => f.name)).toEqual(["PLAN.md", "tasks/T001-x.md"]);

    const stale = await getRun("?epoch=1&worker=box", worker);
    expect(stale.status).toBe(409);
    expect(await stale.json()).toMatchObject({ error: "stale_epoch" });

    const noWorker = await getRun("?epoch=2", worker);
    expect(noWorker.status).toBe(422);
    const otherWorker = await getRun("?epoch=2&worker=other", worker);
    expect(otherWorker.status).toBe(409);

    const denied = await getRun("?epoch=2&worker=box", owner);
    expect(denied.status).toBe(403);
    expect(await denied.json()).toMatchObject({ error: "forbidden" });
  });
});

// Push guards. Fake keys are built at runtime so no key-like literal sits in the repo.
const fakeKey = () => ["sk", "-", "Q".repeat(24)].join("");
const bad = async (res: Response) => (await res.json()) as { error: string; current?: { problems?: { file: string; line: number; code: string }[] } };
const insertRun = (id: string, state: string) =>
  db
    .prepare(
      `INSERT INTO runs(id, task_id, op_id, state, runner, agent, model, project, attempt, queued_at, day_cap, refused_by)
       VALUES(?1, ?2, ?1, ?3, 'runner-a', 'a', 'm', 'p', 1, 1, 50, '[]')`,
    )
    .bind(`run-${id}-${state}`, id, state)
    .run();

describe("push guards", () => {
  it("a second push at base_rev 1 with file A only makes rev 2 with only A", async () => {
    const id = await seed();
    expect((await put(id, { base_rev: 0, layout: "tier3", files: FILES })).status).toBe(200);
    const res = await put(id, { base_rev: 1, layout: "tier3", files: [PLAN_ONLY] });
    expect(res.status).toBe(200);
    const got = (await (await get(id)).json()) as { rev: number; files: { name: string }[] };
    expect(got.rev).toBe(2);
    expect(got.files.map((f) => f.name)).toEqual(["PLAN.md"]);
  });

  it("a stale base_rev 0 after rev 1 is 409 conflict", async () => {
    const id = await seed();
    await put(id, { base_rev: 0, layout: "tier3", files: FILES });
    const res = await put(id, { base_rev: 0, layout: "tier3", files: FILES });
    expect(res.status).toBe(409);
    expect((await bad(res)).error).toBe("conflict");
  });

  it("a push between read and batch makes the second writer 409; GET shows one complete rev", async () => {
    const id = await seed();
    const { bundleHooks } = await import("../src/routes/plan-bundle");
    const other = [{ name: "PLAN.md", text: "- S1 - racer\n" }];
    bundleHooks.afterRead = async () => {
      bundleHooks.afterRead = null;
      expect((await put(id, { base_rev: 0, layout: "tier3", files: other })).status).toBe(200);
    };
    try {
      const res = await put(id, { base_rev: 0, layout: "tier3", files: FILES });
      expect(res.status).toBe(409);
    } finally {
      bundleHooks.afterRead = null;
    }
    const got = (await (await get(id)).json()) as { rev: number; files: { name: string }[] };
    expect(got.rev).toBe(1);
    expect(got.files.map((f) => f.name)).toEqual(["PLAN.md"]);
  });

  it.each(["queued", "running", "needs-input", "review"])("a %s run makes PUT 409 conflict", async (state) => {
    const id = await seed();
    await put(id, { base_rev: 0, layout: "tier3", files: FILES });
    await insertRun(id, state);
    const res = await put(id, { base_rev: 1, layout: "tier3", files: FILES });
    expect(res.status).toBe(409);
    expect((await bad(res)).error).toBe("conflict");
  });

  it("PUT: only owner passes; GET: owner, device, web pass", async () => {
    const id = await seed();
    await put(id, { base_rev: 0, layout: "tier3", files: FILES });
    for (const scope of ["device", "web", "worker", "run", "service:enrich"]) {
      const who = await makeDevice(scope);
      const res = await put(id, { base_rev: 1, layout: "tier3", files: FILES }, who);
      expect(res.status, scope).toBe(403);
      expect((await bad(res)).error).toBe("forbidden");
    }
    for (const scope of ["owner", "device", "web"]) {
      expect((await get(id, "", await makeDevice(scope))).status, scope).toBe(200);
    }
  });

  it("a 65537 byte file is too_large with its name; sum over 262144 and 65 files are refused", async () => {
    const id = await seed();
    const big = { name: "tasks/T001-big.md", text: "a".repeat(65537) };
    const r1 = await put(id, { base_rev: 0, layout: "tier3", files: [PLAN_ONLY, big] });
    expect(r1.status).toBe(413);
    expect(JSON.stringify(await r1.json())).toContain("tasks/T001-big.md");
    const many = Array.from({ length: 5 }, (_, i) => ({ name: `tasks/T00${i}-f.md`, text: "a".repeat(65536) }));
    const r2 = await put(id, { base_rev: 0, layout: "tier3", files: [PLAN_ONLY, ...many] });
    expect(r2.status).toBe(413);
    const sixtyFive = Array.from({ length: 65 }, (_, i) => ({ name: `tasks/T${i}-f.md`, text: "x" }));
    const r3 = await put(id, { base_rev: 0, layout: "tier3", files: sixtyFive });
    expect(r3.status).toBe(413);
    expect((await get(id)).status).toBe(404);
  });

  it("a request body over the read cap is 413 too_large", async () => {
    const id = await seed();
    const res = await put(id, { base_rev: 0, layout: "tier3", files: [{ name: "PLAN.md", text: "a".repeat(3 * 1024 * 1024) }] });
    expect(res.status).toBe(413);
    expect((await bad(res)).error).toBe("too_large");
  });

  it.each(["../x", "/x", "a//b", ".h", "a/../b", "a".repeat(161)])("name %s is 422 rejected with bad_name", async (name) => {
    const id = await seed();
    const res = await put(id, { base_rev: 0, layout: "tier3", files: [PLAN_ONLY, { name, text: "x" }] });
    expect(res.status).toBe(422);
    const b = await bad(res);
    expect(b.error).toBe("rejected");
    expect(b.current?.problems?.some((p) => p.code === "bad_name")).toBe(true);
  });

  it("a key on line 3 is key_like at line 3 and the reply holds no key text", async () => {
    const id = await seed();
    const key = fakeKey();
    const text = `# Task\nfine\nuse ${key} here\n`;
    const res = await put(id, { base_rev: 0, layout: "tier3", files: [PLAN_ONLY, { name: "tasks/T001-k.md", text }] });
    expect(res.status).toBe(422);
    const raw = await res.text();
    expect(raw).not.toContain(key);
    expect(JSON.parse(raw).current.problems).toEqual([{ file: "tasks/T001-k.md", line: 3, code: "key_like" }]);
  });

  it("readyCheck rule 7 sees a key-like line in bundle texts", async () => {
    const { readyCheck } = await import("../src/logic/ready");
    const input = {
      task: { name: "n", delegate: true, project: "p", private: false, done_when: "x", body: "", checks: [], blocked_by: [] },
      project: { repo: "r", checks: {}, repo_plan: false },
      triple: { runner: "runner-a", agent: null, model: null },
      spec: "Build it.",
      plan: null,
      blockers: {},
      bundle: { layout: "tier3", spec_path: null, spec_text: null, steps_error: null, step_count: 1, total_bytes: 10, texts: ["ok", `a\n${fakeKey()}`] },
    } as unknown as Parameters<typeof readyCheck>[0];
    expect(readyCheck(input).reasons).toContain("key_like");
  });

  it("run bundle route: a changed rev is 409 conflict; a deleted bundle is 404", async () => {
    const worker = await makeDevice("worker");
    const id = await seedReady();
    await put(id, { base_rev: 0, layout: "tier3", files: FILES });
    const started = (await (await call("POST", `/v1/tasks/${id}/runs`, { token: owner.token, body: { op_id: ulid() } })).json()) as { run: { id: string } };
    const rid = started.run.id;
    await db.prepare(`UPDATE runs SET state = 'running', epoch = 2, worker = 'box' WHERE id = ?1`).bind(rid).run();
    const getRun = () => call("GET", `/v1/runs/${rid}/bundle?epoch=2&worker=box`, { token: worker.token });
    await db.prepare(`UPDATE plan_bundles SET rev = 9 WHERE task_id = ?1`).bind(id).run();
    const changed = await getRun();
    expect(changed.status).toBe(409);
    expect((await bad(changed)).error).toBe("conflict");
    await db.prepare(`DELETE FROM plan_bundles WHERE task_id = ?1`).bind(id).run();
    expect((await getRun()).status).toBe(404);
  });
});

describe("key-like file names", () => {
  const stored = async (id: string) =>
    (await db.prepare(`SELECT count(*) c FROM task_docs WHERE task_id = ?1 AND kind = 'plan'`).bind(id).first<{ c: number }>())!.c;

  it("a key-shaped valid name is 422 key_like at #index, no key text in the reply, nothing stored", async () => {
    const id = await seed();
    const key = ["sk", "-", "Q".repeat(24)].join("");
    const res = await put(id, { base_rev: 0, layout: "tier3", files: [PLAN_ONLY, { name: `${key}.md`, text: "x" }] });
    expect(res.status).toBe(422);
    const raw = await res.text();
    expect(raw).not.toContain(key);
    expect(JSON.parse(raw).current.problems).toEqual([{ file: "#1", line: 0, code: "key_like" }]);
    expect(await stored(id)).toBe(0);
  });

  it("a key-shaped invalid name and a key-shaped too_large name are never echoed", async () => {
    const id = await seed();
    const key = ["sk", "-", "Q".repeat(24)].join("");
    const r1 = await put(id, { base_rev: 0, layout: "tier3", files: [PLAN_ONLY, { name: `../${key}`, text: "x" }] });
    expect(r1.status).toBe(422);
    expect(await r1.text()).not.toContain(key);
    const r2 = await put(id, { base_rev: 0, layout: "tier3", files: [PLAN_ONLY, { name: `${key}.md`, text: "a".repeat(65537) }] });
    expect(await r2.text()).not.toContain(key);
    expect(await stored(id)).toBe(0);
  });
});

describe("name clashes", () => {
  it.each([
    [["PLAN.md", "plan.md"]],
    [["PLAN.md", "tasks/T001-x.md", "tasks/t001-x.md"]],
    [["PLAN.md", "tasks", "tasks/T001-x.md"]],
    [["PLAN.md", "Tasks", "tasks/T001-x.md"]],
  ])("names %j are 422 rejected with bad_name", async (names) => {
    const id = await seed();
    const files = names.map((name) => ({ name, text: name === "PLAN.md" ? PLAN : "x" }));
    const res = await put(id, { base_rev: 0, layout: "tier3", files });
    expect(res.status).toBe(422);
    expect((await bad(res)).current?.problems?.some((p) => p.code === "bad_name")).toBe(true);
  });
});

describe("key regex runs in linear time", () => {
  it("a 60 KB run of one letter with no digit scans in under 200 ms; real keys still match", async () => {
    const { KEY_LIKE_REGEX } = await import("../src/generated/schema");
    const rx = new RegExp(KEY_LIKE_REGEX);
    for (const text of ["Q".repeat(61440), ("ab".repeat(15) + "-").repeat(2000)]) {
      const t0 = performance.now();
      expect(rx.test(text)).toBe(false);
      expect(performance.now() - t0).toBeLessThan(200);
    }
    for (const row of keyLikeVectors.rows) expect(rx.test(row.text), row.name).toBe(row.flagged);
  });
});

describe("bounded body, name cases, vectors", () => {
  const streamPut = async (id: string, headers: Record<string, string>) => {
    const { handle } = await import("../src/index");
    const chunk = new Uint8Array(256 * 1024).fill(32);
    let sent = 0;
    const stream = new ReadableStream<Uint8Array>({
      pull(c) {
        if (sent >= 8) return c.close();
        sent++;
        c.enqueue(chunk);
      },
    });
    const req = new Request(`http://hub.test/v1/tasks/${id}/plan-bundle`, {
      method: "PUT",
      headers: { authorization: `Bearer ${owner.token}`, "content-type": "application/json", ...headers },
      body: stream,
      duplex: "half",
    } as RequestInit);
    return handle(req, testEnv, { waitUntil() {}, passThroughOnException() {} } as unknown as ExecutionContext);
  };

  it("a chunked 2 MB body with no Content-Length is 413 too_large (blank bytes would be 422 if parsed)", async () => {
    const res = await streamPut(await seed(), {});
    expect(res.status).toBe(413);
    expect((await bad(res)).error).toBe("too_large");
  });

  it("a lying small Content-Length over a 2 MB streamed body is 413 too_large", async () => {
    const res = await streamPut(await seed(), { "content-length": "10" });
    expect(res.status).toBe(413);
  });

  it.each(["a\u0000b.md", "a\b.md", "�.md"])("name %j is 422 rejected", async (name) => {
    const id = await seed();
    const res = await put(id, { base_rev: 0, layout: "tier3", files: [PLAN_ONLY, { name, text: "x" }] });
    expect(res.status).toBe(422);
  });

  it("a 4-segment name and a 160 char name are accepted", async () => {
    const id = await seed();
    const long = ["x".repeat(39), "x".repeat(39), "x".repeat(39), "x".repeat(40)].join("/");
    expect(long).toHaveLength(160);
    const res = await put(id, { base_rev: 0, layout: "tier3", files: [PLAN_ONLY, { name: "a/b/c/d.md", text: "x" }, { name: long, text: "x" }] });
    expect(res.status).toBe(200);
  });

  it("schema/vectors/bundle.json names group matches isBundleName", async () => {
    const { default: v } = await import("../../schema/vectors/bundle.json");
    const { isBundleName } = await import("../src/logic/bundle");
    for (const n of v.names.accept) expect(isBundleName(n), JSON.stringify(n)).toBe(true);
    for (const n of v.names.reject) expect(isBundleName(n), JSON.stringify(n)).toBe(false);
  });
});

describe("name length is checked before the key scan", () => {
  it("a 120 KB name is bad_name and returns fast", async () => {
    const id = await seed();
    const name = "eyJ".repeat(40000);
    const t0 = performance.now();
    const res = await put(id, { base_rev: 0, layout: "tier3", files: [PLAN_ONLY, { name, text: "x" }] });
    expect(performance.now() - t0).toBeLessThan(1500);
    expect(res.status).toBe(422);
    const raw = await res.text();
    expect(JSON.parse(raw).current.problems.map((p: { code: string }) => p.code)).toEqual(["bad_name"]);
  });
});

describe("names scan only prefixed keys", () => {
  it.each([
    "tasks/T004-push-guards-revs-race-active-run.md",
    "issues/ISSUE-12-fix-login-redirect-loop.md",
    "tasks/T012-schema-version-2-migration-notes.md",
    "docs/v2-plan-bundle-storage-layout-decision.md",
    `docs/${"ab12".repeat(10)}.md`,
  ])("name %s is accepted", async (name) => {
    const id = await seed();
    const res = await put(id, { base_rev: 0, layout: "tier3", files: [PLAN_ONLY, { name, text: "x" }] });
    expect(res.status).toBe(200);
  });

  it("a prefixed key-shaped name is key_like at #index and is not echoed", async () => {
    const id = await seed();
    const key = ["gh", "p_", "Q1".repeat(15)].join("");
    const res = await put(id, { base_rev: 0, layout: "tier3", files: [PLAN_ONLY, { name: `docs/${key}.md`, text: "x" }] });
    expect(res.status).toBe(422);
    const raw = await res.text();
    expect(raw).not.toContain(key);
    expect(JSON.parse(raw).current.problems).toEqual([{ file: "#1", line: 0, code: "key_like" }]);
  });

  it("file text still uses the full key regex (a 32-char run with a digit, a lowercase and an uppercase letter is key_like)", async () => {
    const id = await seed();
    const res = await put(id, { base_rev: 0, layout: "tier3", files: [PLAN_ONLY, { name: "docs/a.md", text: "x " + "aQ".repeat(15) + "1a" }] });
    expect(res.status).toBe(422);
  });
});

describe("JWT alternative is bounded", () => {
  it("eyJ x 40000 scans in under 1500 ms in both regexes (the quadratic form took about 9500 ms); a real-shaped JWT still matches", async () => {
    const { KEY_LIKE_REGEX, KEY_LIKE_NAME_REGEX } = await import("../src/generated/schema");
    const jwt = ["eyJ" + "a".repeat(20), "b".repeat(20), "c".repeat(20)].join(".");
    for (const src of [KEY_LIKE_REGEX, KEY_LIKE_NAME_REGEX]) {
      const rx = new RegExp(src);
      const t0 = performance.now();
      expect(rx.test("eyJ".repeat(40000))).toBe(false);
      expect(performance.now() - t0).toBeLessThan(1500);
      expect(rx.test(jwt)).toBe(true);
    }
  });
});

describe("worker and hub agree on the hash", () => {
  it("non-ASCII files hash to the literal the worker test pins (UTF-8 byte length)", async () => {
    const id = await seed();
    const files = [
      { name: "tasks/a.md", text: "é—\u{1F600}\n" },
      { name: "PLAN.md", text: "- S1 - caf\u00e9 \u2014 \u{1F600}\n" },
    ];
    const res = await put(id, { base_rev: 0, layout: "tier3", files });
    expect(res.status).toBe(200);
    expect(((await res.json()) as { sha256: string }).sha256).toBe("c8c4e4bc27627d268ba4ad3cbac25cd819acff3cf988e37a685408fa0bce7814");
  });
});

describe("push errors and spec_path to run start", () => {
  const startSeed = async (n2: string) => {
    await db
      .prepare(
        `INSERT OR IGNORE INTO projects(id, label, repo, default_runner, runner_config, checks, limits)
         VALUES('pbp', 'pbp', 'git@example.com:x/y.git', 'runner-a', '{"runner-a":{"agent":"agent-a","model":"sonnet"}}', '{}', '{"runs_per_day":9}')`,
      )
      .run();
    const id = `pb6-${n2}-${++n}`;
    await db
      .prepare(`INSERT INTO tasks(id, code, name, delegate, project, private, done_when, "column", checks, rev) VALUES(?1, ?2, 'six', 1, 'pbp', 0, 'works', 'ready', '[]', 3)`)
      .bind(id, 6000 + n)
      .run();
    return id;
  };
  const startRun = (id: string) => call("POST", `/v1/tasks/${id}/runs`, { token: owner.token, body: { op_id: ulid() } });

  it("an invalid PLAN.md is rejected with the problems list", async () => {
    const id = await seed();
    const res = await put(id, { base_rev: 0, layout: "tier3", files: [{ name: "PLAN.md", text: "- S1 -x\n" }] });
    expect(res.status).toBe(422); // the code maps `rejected` to 422, the task file says 400
    const body = (await res.json()) as { error: string; current: { problems: unknown[] } };
    expect(body.error).toBe("rejected");
    expect(body.current.problems).toEqual([{ file: "PLAN.md", line: 0, code: "bad_line" }]);
  });

  it("13 steps: the message gives the chain advice", async () => {
    const id = await seed();
    const text = Array.from({ length: 13 }, (_, i) => `- S${i + 1} - step ${i + 1}`).join("\n") + "\n";
    const res = await put(id, { base_rev: 0, layout: "tier3", files: [{ name: "PLAN.md", text }] });
    expect(res.status).toBe(422);
    const body = (await res.json()) as { message: string; current: { problems: { code: string }[] } };
    expect(body.current.problems.map((x) => x.code)).toContain("too_many_steps");
    expect(body.message).toContain("at most 12 steps");
  });

  it("push stores spec_path from the Spec line and the run snapshot pins it", async () => {
    const id = await startSeed("sp");
    const files = [{ name: "PLAN.md", text: "# Plan\nSpec: docs/x.md  (rev abc)\n\n- S1 - only\n" }];
    const pushed = await put(id, { base_rev: 0, layout: "tier3", files });
    expect(pushed.status).toBe(200);
    expect(((await pushed.json()) as { spec_path: string }).spec_path).toBe("docs/x.md");
    expect((await db.prepare(`SELECT spec_path FROM plan_bundles WHERE task_id = ?1`).bind(id).first<{ spec_path: string }>())!.spec_path).toBe("docs/x.md");
    const res = await startRun(id); // no spec doc: spec_path counts as the spec
    expect(res.status).toBe(200);
    const run = ((await res.json()) as { run: { snapshot: { plan: { bundle: { spec_path: string } } } } }).run;
    expect(run.snapshot.plan.bundle.spec_path).toBe("docs/x.md");
  });

  it("a bundle with no spec doc and no spec_path is not ready: no_spec", async () => {
    const id = await startSeed("ns");
    const files = [{ name: "PLAN.md", text: "- S1 - only\n" }];
    expect((await put(id, { base_rev: 0, layout: "tier3", files })).status).toBe(200);
    const res = await startRun(id);
    expect(res.status).toBe(422);
    expect(((await res.json()) as { reasons: string[] }).reasons).toEqual(["no_spec"]);
  });
});

describe("tier2 push, ready and run start", () => {
  const ISSUES = [
    { name: "spec.md", text: "# Spec\nBuild it.\n" },
    { name: "issues/01-first.md", text: "# 01: First slice\n\n**Blocked by:** None (can start immediately)\n" },
    { name: "issues/02-second.md", text: "# 02: Second slice\n\n**Blocked by:** 01 - First slice\n" },
  ];
  it("a tier2 push is 200, and run start checkpoints are the issue titles", async () => {
    const id = await seedReady();
    const res = await put(id, { base_rev: 0, layout: "tier2", files: ISSUES });
    expect(res.status).toBe(200);
    expect(await res.json()).toMatchObject({ layout: "tier2", steps: [{ n: 1, title: "First slice" }, { n: 2, title: "Second slice" }] });
    const run = await call("POST", `/v1/tasks/${id}/runs`, { token: owner.token, body: { op_id: ulid() } });
    expect(run.status).toBe(200);
    const body = (await run.json()) as { run: { checkpoints: { n: number; title: string }[] } };
    expect(body.run.checkpoints).toMatchObject([{ n: 1, title: "First slice" }, { n: 2, title: "Second slice" }]);
  });
  it("a tier2 push with a later dependency is rejected with dependency_order", async () => {
    const id = await seedReady();
    const files = [ISSUES[0], { name: "issues/01-a.md", text: "# 01: A\n\n**Blocked by:** 02\n" }, ISSUES[2]];
    const res = await put(id, { base_rev: 0, layout: "tier2", files });
    expect(res.status).toBe(422);
    expect(await res.json()).toMatchObject({ error: "rejected", current: { problems: [{ file: "issues/01-a.md", line: 3, code: "dependency_order" }] } });
  });
});

describe("tier2 spec_path", () => {
  const ISS = [
    { name: "issues/01-first.md", text: "# 01: First slice@N@N**Blocked by:** None (can start immediately)@N" },
  ];
  const noSpecDoc = async () => {
    const id = await seedReady();
    await db.prepare(`DELETE FROM task_docs WHERE task_id = ?1 AND kind = 'spec'`).bind(id).run();
    return id;
  };
  it("a tier2 push with spec_path and no spec.md is 200; ready is ok; run start pins spec_path", async () => {
    const id = await noSpecDoc();
    const res = await put(id, { base_rev: 0, layout: "tier2", spec_path: "docs/spec.md", files: ISS });
    expect(res.status).toBe(200);
    expect(await res.json()).toMatchObject({ layout: "tier2", spec_path: "docs/spec.md" });
    expect(await (await get(id)).json()).toMatchObject({ spec_path: "docs/spec.md" });
    expect((await toReady(id)).status).toBe(200);
    const run = await call("POST", `/v1/tasks/${id}/runs`, { token: owner.token, body: { op_id: ulid() } });
    expect(run.status).toBe(200);
    const body = (await run.json()) as { run: { snapshot: { plan: { bundle: { spec_path: string } }; spec: unknown } } };
    expect(body.run.snapshot.plan.bundle.spec_path).toBe("docs/spec.md");
    expect(body.run.snapshot.spec).toBeNull();
  });
  it("a tier2 push with spec.md and spec_path is 422 spec_conflict", async () => {
    const id = await seedReady();
    const files = [{ name: "spec.md", text: "# Spec@N" }, ...ISS];
    const res = await put(id, { base_rev: 0, layout: "tier2", spec_path: "docs/spec.md", files });
    expect(res.status).toBe(422);
    expect(JSON.stringify(await res.json())).toContain("spec_conflict");
  });
  it("a tier2 push with neither is 422 missing_spec", async () => {
    const id = await seedReady();
    const res = await put(id, { base_rev: 0, layout: "tier2", files: ISS });
    expect(res.status).toBe(422);
    expect(JSON.stringify(await res.json())).toContain("missing_spec");
  });
  it("a bad spec_path is bad_name on file spec_path; a non-string spec_path is rejected", async () => {
    const id = await seedReady();
    const res = await put(id, { base_rev: 0, layout: "tier2", spec_path: "../x", files: ISS });
    expect(res.status).toBe(422);
    expect(await res.json()).toMatchObject({ current: { problems: [{ file: "spec_path", line: 0, code: "bad_name" }] } });
    const num = await put(id, { base_rev: 0, layout: "tier2", spec_path: 5, files: ISS });
    expect(num.status).toBe(422);
  });
  it("tier3 takes a body spec_path as the spec path (it wins over the PLAN.md Spec line)", async () => {
    const id = await seedReady();
    const res = await put(id, { base_rev: 0, layout: "tier3", spec_path: "docs/spec.md", files: FILES });
    expect(res.status).toBe(200);
    expect(await res.json()).toMatchObject({ spec_path: "docs/spec.md" });
  });
});


describe("step model pairs", () => {
  const taskWith = (model: string | null) => ({
    name: "tasks/T001-x.md",
    text: `---
id: T001
${model ? `model: ${model}
` : ""}---
# Task
body
`,
  });
  const push = (id: string, model: string | null) => put(id, { base_rev: 0, layout: "tier3", files: [{ name: "PLAN.md", text: PLAN }, taskWith(model)] });
  const claimPairs = async (who: TestDevice, pairs: unknown) =>
    call("POST", "/v1/claim", { token: who.token, body: { worker: "box", projects: [], runners: [], agent_pairs: [], model_pairs: pairs, resume_only: false, runner_cfg: {} } });
  let worker: TestDevice;
  beforeAll(async () => {
    worker = await makeDevice("worker");
  });

  it("empty union rejects a step pair; no pair needs no worker", async () => {
    const a = await push(await seed(), "claude:haiku");
    expect(a.status).toBe(422);
    expect(((await a.json()) as { current: { problems: unknown[] } }).current.problems).toEqual([{ file: "tasks/T001-x.md", line: 3, code: "unknown_model_pair" }]);
    expect((await push(await seed(), null)).status).toBe(200);
  });

  it("a claimed pair is accepted, another is rejected", async () => {
    expect((await claimPairs(worker, ["claude:haiku"])).status).toBe(200);
    expect((await push(await seed(), "claude:haiku")).status).toBe(200);
    const bad = await push(await seed(), "claude:other");
    expect(bad.status).toBe(422);
    const body = (await bad.json()) as { error: string; current: { problems: { code: string; file: string }[] } };
    expect(body.error).toBe("rejected");
    expect(body.current.problems).toEqual([{ file: "tasks/T001-x.md", line: 3, code: "unknown_model_pair" }]);
  });

  it("the same list again changes nothing; a new list replaces the old one", async () => {
    const col = () => db.prepare(`SELECT model_pairs AS p FROM devices WHERE id = ?1`).bind(worker.id).first<{ p: string }>();
    await claimPairs(worker, ["claude:haiku", "claude:haiku"]);
    expect((await col())!.p).toBe('["claude:haiku"]');
    await claimPairs(worker, ["claude:haiku"]);
    expect((await push(await seed(), "claude:haiku")).status).toBe(200);
    await claimPairs(worker, ["b:y", "a:x"]);
    expect((await col())!.p).toBe('["a:x","b:y"]');
    expect((await push(await seed(), "claude:haiku")).status).toBe(422);
    expect((await push(await seed(), "a:x")).status).toBe(200);
  });

  it("claim bounds model_pairs: count, length and charset", async () => {
    const col = () => db.prepare(`SELECT model_pairs AS p FROM devices WHERE id = ?1`).bind(worker.id).first<{ p: string }>();
    const before = (await col())!.p;
    for (const pairs of [Array.from({ length: 65 }, (_, i) => `r:m${i}`), ["x".repeat(130)], ["a b:c"], ["a:b'; DROP TABLE devices;--"], ["nocolon"], [":x"]]) {
      expect((await claimPairs(worker, pairs)).status).toBe(422);
    }
    expect((await col())!.p).toBe(before);
  });
});

describe("a revoked device's pairs do not authorize a push", () => {
  it("pairs of a revoked device are ignored", async () => {
    const dev = await makeDevice("worker");
    const claimed = await call("POST", "/v1/claim", { token: dev.token, body: { worker: "box", projects: [], runners: [], agent_pairs: [], model_pairs: ["rv:only"], resume_only: false, runner_cfg: {} } });
    expect(claimed.status).toBe(200);
    const task = { name: "tasks/T001-x.md", text: "---\nid: T001\nmodel: rv:only\n---\n# Task\nbody\n" };
    const go = async () => put(await seed(), { base_rev: 0, layout: "tier3", files: [{ name: "PLAN.md", text: PLAN }, task] });
    expect((await go()).status).toBe(200);
    await db.prepare(`UPDATE devices SET revoked_at = ?1 WHERE id = ?2`).bind(Date.now(), dev.id).run();
    const res = await go();
    expect(res.status).toBe(422);
    expect(((await res.json()) as { current: { problems: unknown[] } }).current.problems).toEqual([{ file: "tasks/T001-x.md", line: 3, code: "unknown_model_pair" }]);
  });
});

describe("DELETE plan-bundle", () => {
  const del = (id: string, who = owner) => call("DELETE", `/v1/tasks/${id}/plan-bundle`, { token: who.token });
  it("owner deletes: {deleted:true}, then GET 404, files gone, one changes row", async () => {
    const id = await seed();
    await put(id, { base_rev: 0, layout: "tier3", files: FILES });
    const res = await del(id);
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ deleted: true });
    expect((await get(id)).status).toBe(404);
    const left = await db.prepare(`SELECT COUNT(*) AS n FROM task_docs WHERE task_id = ?1 AND kind = 'plan' AND name <> ''`).bind(id).first<{ n: number }>();
    expect(left?.n).toBe(0);
    const ch = await db.prepare(`SELECT COUNT(*) AS n FROM changes WHERE entity = 'doc' AND entity_id = ?1 AND field = 'plan-bundle' AND new IS NULL`).bind(id).first<{ n: number }>();
    expect(ch?.n).toBe(1);
  });
  it("no bundle -> 404 not_found; a second delete -> 404", async () => {
    const id = await seed();
    expect((await del(id)).status).toBe(404);
    await put(id, { base_rev: 0, layout: "tier3", files: FILES });
    expect((await del(id)).status).toBe(200);
    expect((await del(id)).status).toBe(404);
  });
  it("an active run -> 409 conflict and the bundle stays", async () => {
    const id = await seed();
    await put(id, { base_rev: 0, layout: "tier3", files: FILES });
    await db
      .prepare(
        `INSERT INTO runs(id, task_id, op_id, state, runner, agent, model, project, attempt, queued_at, day_cap, refused_by)
         VALUES(?1, ?2, ?1, 'review', 'runner-a', 'a', 'm', 'p', 1, 1, 50, '[]')`,
      )
      .bind(`run-${id}`, id)
      .run();
    const res = await del(id);
    expect(res.status).toBe(409);
    expect((await res.json() as { error: string }).error).toBe("conflict");
    expect((await get(id)).status).toBe(200);
  });
  it("device, web, worker tokens -> 403 and the bundle stays", async () => {
    const id = await seed();
    await put(id, { base_rev: 0, layout: "tier3", files: FILES });
    for (const kind of ["device", "web", "worker"] as const) {
      const who = await makeDevice(kind);
      expect((await del(id, who)).status).toBe(403);
    }
    expect((await get(id)).status).toBe(200);
  });
});
