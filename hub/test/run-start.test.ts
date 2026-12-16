import { beforeAll, afterEach, describe, expect, it } from "vitest";
import { startHooks, slug } from "../src/routes/runs-start";
import { ulid } from "../src/ulid";
import { call, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Obj = Record<string, unknown>;
let owner: TestDevice;
let device: TestDevice;
let web: TestDevice;
let n = 0;

const PLAN = "# Plan\n- S1 - first step\n- S2 - second step\n- S3 - third step\n";
const SPEC = "Build the thing.";

async function seedProject(id: string, fields: Obj = {}) {
  const p: Obj = {
    id,
    label: id,
    repo: "git@example.com:x/y.git",
    default_runner: "runner-a",
    runner_config: JSON.stringify({ "runner-a": { agent: "agent-a", model: "sonnet" } }),
    checks: JSON.stringify({ unit: "pytest -q", lint: "ruff check ." }),
    limits: JSON.stringify({ runs_per_day: 4 }),
    ...fields,
  };
  const cols = Object.keys(p);
  await db
    .prepare(`INSERT INTO projects(${cols.join(",")}) VALUES(${cols.map((_, i) => `?${i + 1}`).join(",")})`)
    .bind(...cols.map((c) => p[c]))
    .run();
}

async function seedTask(fields: Obj = {}, docs: { spec?: string | null; plan?: string | null } = {}) {
  const k = ++n;
  const t: Obj = {
    id: `rs-${k}`,
    code: 1000 + k,
    name: "Fuzzy Search: add it!",
    delegate: 1,
    project: "rsp",
    private: 0,
    done_when: "search works",
    column: "ready",
    checks: JSON.stringify(["unit", "lint"]),
    rev: 3,
    ...fields,
  };
  const cols = Object.keys(t);
  await db
    .prepare(`INSERT INTO tasks(${cols.map((c) => `"${c}"`).join(",")}) VALUES(${cols.map((_, i) => `?${i + 1}`).join(",")})`)
    .bind(...cols.map((c) => t[c]))
    .run();
  const spec = docs.spec === undefined ? SPEC : docs.spec;
  const plan = docs.plan === undefined ? PLAN : docs.plan;
  if (spec !== null) await putDoc(t.id as string, "spec", spec, "laptop", 3);
  if (plan !== null) await putDoc(t.id as string, "plan", plan, "phone", 2);
  return t.id as string;
}
const putDoc = (id: string, kind: string, text: string, by: string, rev: number) =>
  db
    .prepare(`INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by) VALUES(?1, ?2, '', ?3, ?4, ?5, '2026-11-02T00:00:00.000Z', ?6)`)
    .bind(id, kind, rev, text, text.length, by)
    .run();

const start = (id: string, body: Obj = {}, who = owner) =>
  call("POST", `/v1/tasks/${id}/runs`, { token: who.token, body: { op_id: ulid(), ...body } });
const one = async <T = Obj>(sql: string, ...binds: unknown[]) => (await db.prepare(sql).bind(...binds).first<T>()) as T;
const count = async (sql: string, ...binds: unknown[]) => (await one<{ c: number }>(sql, ...binds)).c;
type Run = Obj & { id: string; state: string; snapshot: Obj; checkpoints: Obj[]; branch: string; runner: string; agent: string | null; model: string | null };
const runOf = async (res: Response) => ((await res.json()) as { run: Run }).run;
const err = async (res: Response) => (await res.json()) as { error: string; reasons?: string[]; queued_reason?: string | null; message: string };

beforeAll(async () => {
  owner = await makeDevice("owner");
  device = await makeDevice("device");
  web = await makeDevice("web");
  await seedProject("rsp");
});
afterEach(() => {
  startHooks.afterRead = null;
});

describe("valid start", () => {
  it("makes a queued run with snapshot, pending checkpoints, branch, and moves the task to run", async () => {
    const id = await seedTask();
    const res = await start(id, { run_at: "2026-11-20T10:00:00Z" });
    expect(res.status).toBe(200);
    const run = await runOf(res);
    expect(run).toMatchObject({
      state: "queued",
      task_id: id,
      runner: "runner-a",
      agent: "agent-a",
      model: "sonnet",
      project: "rsp",
      branch: "impl/1001-fuzzy-search-add-it".replace("1001", String(1000 + n)),
      run_at: Date.parse("2026-11-20T10:00:00Z"),
      day_cap: 4,
      attempt: 0,
      epoch: 0,
      started: 0,
      reason: null,
      refused_by: [],
    });
    expect(run.id).toMatch(/^[0-9A-HJKMNP-TV-Z]{26}$/);
    expect(run.snapshot).toEqual({
      spec: { rev: 3, updated_by: "laptop", text: SPEC },
      plan: { rev: 2, updated_by: "phone", text: PLAN },
      checks: ["unit", "lint"],
      spec_branch: null,
      base_branch: null,
      spec_path: null,
    });
    expect(run.checkpoints).toEqual([
      { n: 1, title: "first step", state: "pending", commit: null, epoch: 0, at: null },
      { n: 2, title: "second step", state: "pending", commit: null, epoch: 0, at: null },
      { n: 3, title: "third step", state: "pending", commit: null, epoch: 0, at: null },
    ]);
    expect(await one(`SELECT "column", rev FROM tasks WHERE id = ?1`, id)).toEqual({ column: "run", rev: 4 });
    const ch = (await db.prepare(`SELECT entity, field, old, new, actor FROM changes WHERE entity_id IN (?1, ?2) ORDER BY seq`).bind(id, run.id).all()).results;
    expect(ch).toEqual([
      { entity: "run", field: "create", old: null, new: "queued", actor: owner.id },
      { entity: "task", field: "column", old: "ready", new: "run", actor: owner.id },
    ]);
  });

  it("the branch follows the slug rule: ascii fold, 40 chars, untitled fallback", () => {
    expect(slug("Café  déjà vu!!")).toBe("cafe-deja-vu");
    expect(slug("***")).toBe("untitled");
    expect(slug("a".repeat(39) + " bbbb")).toBe("a".repeat(39));
  });

  it("an undone blocker starts the run queued with reason waiting for #NNN", async () => {
    const blocker = await seedTask({ status: "todo", code: 7001 });
    const id = await seedTask({ blocked_by: JSON.stringify([blocker]) });
    const run = await runOf(await start(id));
    expect(run).toMatchObject({ state: "queued", reason: "waiting for #7001" });
  });

  it("a done blocker gives no reason", async () => {
    const blocker = await seedTask({ status: "done", code: 7002 });
    const id = await seedTask({ blocked_by: JSON.stringify([blocker]) });
    expect((await runOf(await start(id))).reason).toBeNull();
  });

  it("a runner override changes the triple; the owner may set the model", async () => {
    const id = await seedTask();
    const run = await runOf(await start(id, { runner: "claude-plan", agent: "a1", model: "opus" }));
    expect(run).toMatchObject({ runner: "claude-plan", agent: "a1", model: "opus" });
  });

  it("device and web may override runner and agent", async () => {
    for (const who of [device, web]) {
      const id = await seedTask();
      const run = await runOf(await start(id, { runner: "runner-b", agent: "x" }, who));
      expect(run).toMatchObject({ runner: "runner-b", agent: "x", model: null });
    }
  });

  it("GET /tasks/:id shows the runs summary", async () => {
    const id = await seedTask();
    const run = await runOf(await start(id));
    expect(run.phase).toBe("run");
    const r = await call("GET", `/v1/tasks/${id}`, { token: owner.token });
    const b = (await r.json()) as { task: Obj; runs: Obj[] };
    expect(b.task.column).toBe("run");
    expect(b.runs).toHaveLength(1);
    expect(b.runs[0]).toMatchObject({ id: run.id, state: "queued", phase: "run", runner: "runner-a", branch: run.branch });
  });

  it("a bad body is 422; shadow mode refuses the route", async () => {
    const id = await seedTask();
    for (const body of [{}, { op_id: "nope" }, { op_id: ulid(), run_at: "tomorrow" }, { op_id: ulid(), runner: "bad name" }]) {
      const res = await call("POST", `/v1/tasks/${id}/runs`, { token: owner.token, body });
      expect(res.status).toBe(422);
    }
    expect((await call("POST", `/v1/tasks/${id}/runs`, { token: owner.token })).status).toBe(422);
    await db.prepare(`UPDATE meta SET value = 'shadow' WHERE "key" = 'mode'`).run();
    try {
      expect((await start(id)).status).toBe(403);
    } finally {
      await db.prepare(`UPDATE meta SET value = 'live' WHERE "key" = 'mode'`).run();
    }
    expect(await count(`SELECT COUNT(*) AS c FROM runs WHERE task_id = ?1`, id)).toBe(0);
  });

  it("an unknown task is 404; a worker token is 403", async () => {
    expect((await start("nope")).status).toBe(404);
    const w = await makeDevice("worker");
    expect((await start("nope", {}, w)).status).toBe(403);
  });
});

describe("replay", () => {
  it("the same op_id returns the same run and makes no second row", async () => {
    const id = await seedTask();
    const op_id = ulid();
    const a = await runOf(await start(id, { op_id }));
    const res = await start(id, { op_id });
    expect(res.status).toBe(200);
    const b = await runOf(res);
    expect(b.id).toBe(a.id);
    expect(await count(`SELECT COUNT(*) AS c FROM runs WHERE task_id = ?1`, id)).toBe(1);
    expect(await count(`SELECT COUNT(*) AS c FROM checkpoints WHERE run_id = ?1`, a.id)).toBe(3);
    expect(await count(`SELECT COUNT(*) AS c FROM changes WHERE entity_id = ?1`, id)).toBe(1);
    expect(await one(`SELECT rev FROM tasks WHERE id = ?1`, id)).toEqual({ rev: 4 });
  });

  it("replay after the start returns 200 with the same run, not 409, though the task has an active run", async () => {
    const id = await seedTask();
    const op_id = ulid();
    const a = await runOf(await start(id, { op_id }));
    await db.prepare(`UPDATE tasks SET private = 1 WHERE id = ?1`).bind(id).run(); // would fail a fresh start too
    const res = await start(id, { op_id });
    expect(res.status).toBe(200);
    expect((await runOf(res)).id).toBe(a.id);
  });

  it("an op_id of another task is 409", async () => {
    const a = await seedTask();
    const b = await seedTask();
    const op_id = ulid();
    await start(a, { op_id });
    expect((await start(b, { op_id })).status).toBe(409);
  });

  it("two parallel starts with one op_id give one run", async () => {
    const id = await seedTask();
    const op_id = ulid();
    const [x, y] = await Promise.all([start(id, { op_id }), start(id, { op_id })]);
    expect([x.status, y.status].every((s) => s === 200 || s === 409)).toBe(true);
    expect(await count(`SELECT COUNT(*) AS c FROM runs WHERE task_id = ?1`, id)).toBe(1);
  });
});

describe("refusals", () => {
  it("lists every reason in a 422 not_ready, no run, no move", async () => {
    const id = await seedTask({ done_when: null, project: "rsp", checks: JSON.stringify(["nope"]) }, { spec: null, plan: null });
    const res = await start(id);
    expect(res.status).toBe(422);
    const e = await err(res);
    expect(e.error).toBe("not_ready");
    expect(e.reasons).toEqual(["no_done_when", "no_spec", "no_plan", "unknown_check"]);
    expect(e.message).toContain("no_spec");
    expect(await count(`SELECT COUNT(*) AS c FROM runs WHERE task_id = ?1`, id)).toBe(0);
    expect(await one(`SELECT "column" AS c FROM tasks WHERE id = ?1`, id)).toEqual({ c: "ready" });
  });

  it("renders queued_reason and extra reason codes", async () => {
    const blocker = await seedTask({ status: "todo", code: 7100 });
    const id = await seedTask({ blocked_by: JSON.stringify([blocker, "missing-id"]) });
    const e = await err(await start(id));
    expect(e.reasons).toEqual(["unknown_blocker"]);
    expect(e.queued_reason).toBe("waiting for #7100");
  });

  it("no project and a project without repo fail", async () => {
    const a = await err(await start(await seedTask({ project: null })));
    expect(a.reasons).toContain("no_project");
    await seedProject("norepo", { repo: null });
    const b = await err(await start(await seedTask({ project: "norepo" })));
    expect(b.reasons).toContain("no_repo");
    const c = await err(await start(await seedTask({ project: "ghost" })));
    expect(c.reasons).toContain("project_missing");
  });

  it("a plan with 13 steps and a key-like string fail", async () => {
    const plan = Array.from({ length: 13 }, (_, i) => `- S${i + 1} - step`).join("\n");
    const e = await err(await start(await seedTask({}, { plan, spec: "token ghp_" + "a".repeat(36) })));
    expect(e.reasons).toEqual(expect.arrayContaining(["too_many_steps", "key_like"]));
  });

  it("a private task is 422 and never starts (negative)", async () => {
    const id = await seedTask({ private: 1 });
    const res = await start(id);
    expect(res.status).toBe(422);
    expect((await err(res)).reasons).toEqual(["private"]);
    expect(await count(`SELECT COUNT(*) AS c FROM runs WHERE task_id = ?1`, id)).toBe(0);
  });

  it("a plain task (no delegate) is 422 not_delegated", async () => {
    const e = await err(await start(await seedTask({ delegate: null })));
    expect(e.reasons).toContain("not_delegated");
  });

  it("a device or web model override is 403 (negative), before the ready check", async () => {
    for (const who of [device, web]) {
      const id = await seedTask({ private: 1 });
      const res = await start(id, { model: "opus" }, who);
      expect(res.status).toBe(403);
      expect((await err(res)).error).toBe("forbidden");
      expect(await count(`SELECT COUNT(*) AS c FROM runs WHERE task_id = ?1`, id)).toBe(0);
    }
  });

  it("an active run (queued, running, needs-input, review) is 409; an ended run is not", async () => {
    for (const state of ["queued", "running", "needs-input", "review"]) {
      const id = await seedTask();
      await db.prepare(`INSERT INTO runs(id, task_id, op_id, state) VALUES(?1, ?2, ?3, ?4)`).bind(ulid(), id, ulid(), state).run();
      const res = await start(id);
      expect(res.status, state).toBe(409);
      expect((await err(res)).error).toBe("conflict");
    }
    for (const state of ["failed", "rejected", "cancelled", "done"]) {
      const id = await seedTask();
      await db.prepare(`INSERT INTO runs(id, task_id, op_id, state) VALUES(?1, ?2, ?3, ?4)`).bind(ulid(), id, ulid(), state).run();
      expect((await start(id)).status, state).toBe(200);
    }
  });

  it("a second start with a new op_id after a good start is 409", async () => {
    const id = await seedTask();
    expect((await start(id)).status).toBe(200);
    expect((await start(id)).status).toBe(409);
    expect(await count(`SELECT COUNT(*) AS c FROM runs WHERE task_id = ?1`, id)).toBe(1);
  });
});

describe("guard on revs read", () => {
  it("a task rev change between read and insert is 409 and leaves no run", async () => {
    const id = await seedTask();
    startHooks.afterRead = async () => {
      await db.prepare(`UPDATE tasks SET rev = rev + 1 WHERE id = ?1`).bind(id).run();
    };
    const res = await start(id);
    expect(res.status).toBe(409);
    expect((await err(res)).error).toBe("conflict");
    expect(await count(`SELECT COUNT(*) AS c FROM runs WHERE task_id = ?1`, id)).toBe(0);
    expect(await count(`SELECT COUNT(*) AS c FROM changes WHERE entity_id = ?1`, id)).toBe(0);
    expect(await one(`SELECT "column" AS c, rev FROM tasks WHERE id = ?1`, id)).toEqual({ c: "ready", rev: 4 });
  });

  it("a spec or plan rev change between read and insert is 409 and leaves no run", async () => {
    for (const kind of ["spec", "plan"]) {
      const id = await seedTask();
      startHooks.afterRead = async () => {
        await db.prepare(`UPDATE task_docs SET rev = rev + 1 WHERE task_id = ?1 AND kind = ?2`).bind(id, kind).run();
      };
      expect((await start(id)).status, kind).toBe(409);
      expect(await count(`SELECT COUNT(*) AS c FROM runs WHERE task_id = ?1`, id)).toBe(0);
      expect(await count(`SELECT COUNT(*) AS c FROM checkpoints WHERE run_id IN (SELECT id FROM runs WHERE task_id = ?1)`, id)).toBe(0);
      expect(await one(`SELECT "column" AS c FROM tasks WHERE id = ?1`, id)).toEqual({ c: "ready" });
    }
  });

  it("a retry after the 409 succeeds", async () => {
    const id = await seedTask();
    const op_id = ulid();
    startHooks.afterRead = async () => {
      await db.prepare(`UPDATE task_docs SET rev = rev + 1 WHERE task_id = ?1 AND kind = 'spec'`).bind(id).run();
      startHooks.afterRead = null;
    };
    expect((await start(id, { op_id })).status).toBe(409);
    const res = await start(id, { op_id });
    expect(res.status).toBe(200);
    expect((await runOf(res)).snapshot.spec).toMatchObject({ rev: 4 });
  });

  it("a run made by a parallel start is caught by the SQL active-run guard", async () => {
    const id = await seedTask();
    startHooks.afterRead = async () => {
      await db.prepare(`INSERT INTO runs(id, task_id, op_id, state) VALUES(?1, ?2, ?3, 'queued')`).bind(ulid(), id, ulid()).run();
    };
    expect((await start(id)).status).toBe(409);
    expect(await count(`SELECT COUNT(*) AS c FROM runs WHERE task_id = ?1`, id)).toBe(1);
  });
});

describe("move to ready is a dry run", () => {
  const move = (id: string, to: string, who = owner) => call("POST", `/v1/tasks/${id}/column`, { token: who.token, body: { to } });

  it("passes -> column ready, no run made", async () => {
    const id = await seedTask({ column: "plan" });
    const res = await move(id, "ready");
    expect(res.status).toBe(200);
    expect(await res.json()).toMatchObject({ column: "ready" });
    expect(await count(`SELECT COUNT(*) AS c FROM runs WHERE task_id = ?1`, id)).toBe(0);
  });

  it("fails -> 422 not_ready with the same reasons as a start; the column stays", async () => {
    const id = await seedTask({ column: "plan", done_when: null, private: 1 }, { plan: null });
    const m = await move(id, "ready");
    expect(m.status).toBe(422);
    const e = await err(m);
    expect(e.error).toBe("not_ready");
    const s = await err(await start(id));
    expect(e.reasons).toEqual(s.reasons);
    expect(e.reasons).toEqual(["no_done_when", "no_plan", "private"]);
    expect(await one(`SELECT "column" AS c FROM tasks WHERE id = ?1`, id)).toEqual({ c: "plan" });
  });

  it("an undone blocker passes and shows no reasons; unknown task is 404", async () => {
    const blocker = await seedTask({ status: "todo", code: 7200 });
    const id = await seedTask({ column: "plan", blocked_by: JSON.stringify([blocker]) });
    expect((await move(id, "ready")).status).toBe(200);
    expect((await move("nope", "ready")).status).toBe(404);
  });

  it("device scope may move to ready", async () => {
    const id = await seedTask({ column: "plan" });
    expect((await move(id, "ready", device)).status).toBe(200);
  });
});

describe("worker project onboarding preflight", () => {
  it("rejects run start and ready move when a worker reports projects without the task's project", async () => {
    const worker = await makeDevice("worker");
    const claimRes = await call("POST", "/v1/claim", {
      token: worker.token,
      body: {
        worker: "box",
        projects: ["other-proj"],
        runners: ["runner-a"],
        agent_pairs: ["runner-a:agent-a"],
        model_pairs: ["runner-a:sonnet"],
        runner_cfg: {},
      },
    });
    expect(claimRes.status).toBe(200);

    const id = await seedTask({ column: "plan" });
    const moveRes = await call("POST", `/v1/tasks/${id}/column`, { token: owner.token, body: { to: "ready" } });
    expect(moveRes.status).toBe(422);
    expect((await err(moveRes)).message).toContain("th project onboard rsp");

    const startRes = await start(id);
    expect(startRes.status).toBe(422);
    expect((await err(startRes)).message).toContain("th project onboard rsp");

    // Once the worker reports the project, both succeed.
    await call("POST", "/v1/claim", {
      token: worker.token,
      body: {
        worker: "box",
        projects: ["other-proj", "rsp"],
        runners: ["runner-a"],
        agent_pairs: ["runner-a:agent-a"],
        model_pairs: ["runner-a:sonnet"],
        runner_cfg: {},
      },
    });
    expect((await call("POST", `/v1/tasks/${id}/column`, { token: owner.token, body: { to: "ready" } })).status).toBe(200);
    expect((await start(id)).status).toBe(200);
  });
});

describe("spec branch pinning", () => {
  async function seedBundle(id: string, specPath: string) {
    await db
      .prepare(
        `INSERT INTO plan_bundles(task_id, rev, layout, spec_path, manifest, total_bytes, sha256, pushed_at, pushed_by)
         VALUES(?1, 1, 'tier2', ?2, ?3, 10, 'h', '2026-11-02T00:00:00.000Z', 'laptop')`,
      )
      .bind(id, specPath, JSON.stringify({ steps: [{ n: 1, title: "a", files: ["issues/01-a.md"], gate: null, model: null, requirements: [] }] }))
      .run();
    await db
      .prepare(`INSERT INTO task_docs(task_id, kind, name, rev, text, size, updated, updated_by) VALUES(?1, 'plan', 'issues/01-a.md', 1, '# a', 3, '2026-11-02T00:00:00.000Z', 'laptop')`)
      .bind(id)
      .run();
  }
  const runCount = (id: string) => count(`SELECT count(*) c FROM runs WHERE task_id = ?1`, id);

  it("pins spec_branch as spec_branch and base_branch, and spec_path from the task", async () => {
    const id = await seedTask({ spec_branch: "feat/x", spec_path: "docs/a.md" });
    const res = await start(id);
    expect(res.status).toBe(200);
    expect((await runOf(res)).snapshot).toMatchObject({ spec_branch: "feat/x", base_branch: "feat/x", spec_path: "docs/a.md" });
  });

  it("takes spec_path from the bundle when the task has none", async () => {
    const id = await seedTask({ spec_branch: "feat/x" }, { plan: null, spec: null });
    await seedBundle(id, "docs/b.md");
    const res = await start(id);
    expect(res.status).toBe(200);
    expect((await runOf(res)).snapshot).toMatchObject({ spec_branch: "feat/x", base_branch: "feat/x", spec_path: "docs/b.md" });
  });

  it("accepts equal task and bundle spec paths", async () => {
    const id = await seedTask({ spec_path: "docs/b.md" }, { plan: null, spec: null });
    await seedBundle(id, "docs/b.md");
    const res = await start(id);
    expect(res.status).toBe(200);
    expect((await runOf(res)).snapshot).toMatchObject({ spec_branch: null, base_branch: null, spec_path: "docs/b.md" });
  });

  it("rejects a reserved spec_branch stored by SQL bypass: 422, no run", async () => {
    const id = await seedTask({ spec_branch: "main" });
    const res = await start(id);
    expect(res.status).toBe(422);
    expect((await err(res)).error).toBe("rejected");
    expect(await runCount(id)).toBe(0);
  });

  it("rejects an invalid spec_path stored by SQL bypass: 422, no run", async () => {
    const id = await seedTask({ spec_branch: "feat/x", spec_path: "../x.md" });
    const res = await start(id);
    expect(res.status).toBe(422);
    expect((await err(res)).error).toBe("rejected");
    expect(await runCount(id)).toBe(0);
  });

  it("rejects differing task and bundle spec paths: 422, no run", async () => {
    const id = await seedTask({ spec_branch: "feat/x", spec_path: "docs/a.md" }, { plan: null, spec: null });
    await seedBundle(id, "docs/b.md");
    const res = await start(id);
    expect(res.status).toBe(422);
    expect((await err(res)).error).toBe("rejected");
    expect(await runCount(id)).toBe(0);
    expect(await one(`SELECT "column" FROM tasks WHERE id = ?1`, id)).toEqual({ column: "ready" });
  });
});
