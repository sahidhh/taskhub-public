import { describe, expect, it } from "vitest";
import { call, makeDevice, testEnv } from "./helpers";

type Rec = Record<string, unknown>;
type Change = { entity: string; entity_id: string; field: string | null; old: string | null; new: string | null; actor: string };

const changesFor = async (entity: string, id: string) =>
  (
    await testEnv.DB.prepare(
      `SELECT entity, entity_id, field, old, new, actor FROM changes WHERE entity = ?1 AND entity_id = ?2 ORDER BY seq`,
    )
      .bind(entity, id)
      .all<Change>()
  ).results;

const get = async (token: string, path: string, key: string) =>
  ((await (await call("GET", `/v1/${path}`, { token })).json()) as Record<string, Rec[]>)[key];

describe("owner creates and patches", () => {
  it("section: create, patch two fields -> rev +1 and one changes row per changed field", async () => {
    const owner = await makeDevice("owner");
    const res = await call("POST", "/v1/sections", {
      token: owner.token,
      body: { id: "reading", label: "Reading", icon: '<path d="M1 1"/>', color: "#112233" },
    });
    expect(res.status).toBe(201);
    const made = (await res.json()) as Rec;
    expect(made).toMatchObject({ id: "reading", label: "Reading", rev: 1, archived: 0, order: 8 });
    expect(await changesFor("section", "reading")).toHaveLength(1); // the create row

    const p = await call("PATCH", "/v1/sections/reading", {
      token: owner.token,
      body: { label: "Reading list", color: "#445566", icon: '<path d="M1 1"/>' }, // icon unchanged
    });
    expect(p.status).toBe(200);
    const after = (await p.json()) as Rec;
    expect(after).toMatchObject({ label: "Reading list", color: "#445566", rev: 2 });

    const rows = (await changesFor("section", "reading")).slice(1);
    expect(rows.map((r) => r.field).sort()).toEqual(["color", "label"]);
    const label = rows.find((r) => r.field === "label")!;
    expect([label.old, label.new, label.actor]).toEqual(["Reading", "Reading list", owner.id]);
  });

  it("a patch that changes nothing keeps rev and writes no changes row", async () => {
    const owner = await makeDevice("owner");
    await call("POST", "/v1/sections", {
      token: owner.token,
      body: { id: "noop", label: "Noop", icon: "<path/>", color: "#000000" },
    });
    const before = (await changesFor("section", "noop")).length;
    const res = await call("PATCH", "/v1/sections/noop", { token: owner.token, body: { label: "Noop", id: "noop" } });
    expect(res.status).toBe(200);
    expect(((await res.json()) as Rec).rev).toBe(1);
    expect((await changesFor("section", "noop")).length).toBe(before);
  });

  it("project: create and patch limits, checks, runner_config; GET returns parsed JSON", async () => {
    const owner = await makeDevice("owner");
    const res = await call("POST", "/v1/projects", {
      token: owner.token,
      body: {
        id: "proj-a",
        label: "Knowledge base",
        repo: "git@github.com:example/repo.git",
        default_runner: "runner-b",
        runner_config: { "runner-b": { agent: "agent-a", model: "sonnet" } },
        checks: { unit: "pytest -q", lint: "ruff check ." },
        limits: { timeout_min: 60, max_fix_rounds: 2 },
        auto_accept: false,
        color: "#6750A4",
      },
    });
    expect(res.status).toBe(201);
    const made = (await res.json()) as Rec;
    expect(made).toMatchObject({
      id: "proj-a",
      rev: 1,
      auto_accept: 0,
      archived: 0,
      runner_config: { "runner-b": { agent: "agent-a", model: "sonnet" } },
      checks: { unit: "pytest -q", lint: "ruff check ." },
      limits: { timeout_min: 60, max_fix_rounds: 2 },
    });

    const p = await call("PATCH", "/v1/projects/proj-a", {
      token: owner.token,
      body: { limits: { timeout_min: 90 }, auto_accept: true, default_runner: null, label: "Knowledge base" },
    });
    expect(p.status).toBe(200);
    expect((await p.json()) as Rec).toMatchObject({ rev: 2, auto_accept: 1, default_runner: null, limits: { timeout_min: 90 } });
    const rows = (await changesFor("project", "proj-a")).slice(1);
    expect(rows.map((r) => r.field).sort()).toEqual(["auto_accept", "default_runner", "limits"]);
    expect(rows.find((r) => r.field === "limits")!.new).toBe('{"timeout_min":90}');

    const list = await get(owner.token, "projects", "projects");
    expect(list.find((r) => r.id === "proj-a")).toMatchObject({ limits: { timeout_min: 90 } });
  });

  it("project plan_dir: patch a relative path, null clears it, unsafe paths are rejected", async () => {
    const owner = await makeDevice("owner");
    await call("POST", "/v1/projects", { token: owner.token, body: { id: "pd", label: "PD" } });
    const ok = await call("PATCH", "/v1/projects/pd", { token: owner.token, body: { plan_dir: ".scratch/x" } });
    expect(ok.status).toBe(200);
    expect(((await ok.json()) as Rec).plan_dir).toBe(".scratch/x");
    expect((await get(owner.token, "projects", "projects")).find((r) => r.id === "pd")).toMatchObject({ plan_dir: ".scratch/x" });
    for (const bad of ["/abs", "a/../b", "..", "a\\b", "a\u0000b", "", "x".repeat(161)]) {
      const res = await call("PATCH", "/v1/projects/pd", { token: owner.token, body: { plan_dir: bad } });
      expect(res.status, JSON.stringify(bad)).toBe(422);
      expect(((await res.json()) as Rec).error).toBe("rejected");
    }
    const cleared = await call("PATCH", "/v1/projects/pd", { token: owner.token, body: { plan_dir: null } });
    expect(((await cleared.json()) as Rec).plan_dir).toBeNull();
  });

  it("key order does not matter: an equal JSON value is no change", async () => {
    const owner = await makeDevice("owner");
    await call("POST", "/v1/projects", {
      token: owner.token,
      body: { id: "order-p", label: "P", checks: { b: "2", a: "1" } },
    });
    const res = await call("PATCH", "/v1/projects/order-p", { token: owner.token, body: { checks: { a: "1", b: "2" } } });
    expect(((await res.json()) as Rec).rev).toBe(1);
  });

  it("column: create and patch; columns have no rev; GET is ordered", async () => {
    const owner = await makeDevice("owner");
    const res = await call("POST", "/v1/columns", {
      token: owner.token,
      body: { id: "qa", label: "QA", stage: "review", trigger: "manual", order: 99 },
    });
    expect(res.status).toBe(201);
    expect(Object.keys((await res.json()) as Rec)).not.toContain("rev");
    const p = await call("PATCH", "/v1/columns/qa", { token: owner.token, body: { label: "Quality", gate: "review" } });
    expect(p.status).toBe(200);
    expect(((await changesFor("column", "qa")).slice(1)).map((r) => r.field).sort()).toEqual(["gate", "label"]);
    const cols = await get(owner.token, "columns", "columns");
    expect(cols.map((c) => c.id).slice(0, 7)).toEqual(["idea", "spec", "plan", "ready", "run", "review", "done"]);
    expect(cols.at(-1)!.id).toBe("qa");
  });

  it("seeds are readable: 7 sections, 7 seeded columns", async () => {
    const owner = await makeDevice("owner");
    const sections = await get(owner.token, "sections", "sections");
    expect(sections.slice(0, 7).map((s) => s.id)).toEqual([
      "working", "pending", "todo", "idea", "enhancement", "backlog", "to-learn",
    ]);
  });

  it("a duplicate id is 409 conflict with the existing record", async () => {
    const owner = await makeDevice("owner");
    const body = { id: "dup", label: "Dup", icon: "<path/>", color: "#000000" };
    expect((await call("POST", "/v1/sections", { token: owner.token, body })).status).toBe(201);
    const res = await call("POST", "/v1/sections", { token: owner.token, body: { ...body, label: "Other" } });
    expect(res.status).toBe(409);
    const err = (await res.json()) as { error: string; current: Rec };
    expect(err.error).toBe("conflict");
    expect(err.current.label).toBe("Dup");
    expect(await changesFor("section", "dup")).toHaveLength(1);
  });

  it("an unknown id is 404", async () => {
    const owner = await makeDevice("owner");
    const res = await call("PATCH", "/v1/projects/ghost", { token: owner.token, body: { label: "x" } });
    expect(res.status).toBe(404);
  });
});

describe("archive", () => {
  it("PATCH {archived:true} keeps the row in GET with archived 1", async () => {
    const owner = await makeDevice("owner");
    await call("POST", "/v1/projects", { token: owner.token, body: { id: "old-p", label: "Old" } });
    const res = await call("PATCH", "/v1/projects/old-p", { token: owner.token, body: { archived: true } });
    expect(((await res.json()) as Rec)).toMatchObject({ archived: 1, rev: 2 });
    const row = (await get(owner.token, "projects", "projects")).find((p) => p.id === "old-p");
    expect(row?.archived).toBe(1);

    await call("PATCH", "/v1/sections/todo", { token: owner.token, body: { archived: true } });
    expect((await get(owner.token, "sections", "sections")).find((s) => s.id === "todo")?.archived).toBe(1);
    await call("PATCH", "/v1/sections/todo", { token: owner.token, body: { archived: false } });
  });
});

describe("negatives", () => {
  it("device scope cannot POST or PATCH", async () => {
    const dev = await makeDevice("device");
    for (const [m, p] of [
      ["POST", "/v1/sections"], ["POST", "/v1/projects"], ["POST", "/v1/columns"],
      ["PATCH", "/v1/sections/todo"], ["PATCH", "/v1/projects/proj-a"], ["PATCH", "/v1/columns/run"],
    ] as const) {
      const res = await call(m, p, { token: dev.token, body: { label: "x" } });
      expect(res.status, `${m} ${p}`).toBe(403);
    }
    expect((await call("GET", "/v1/sections", { token: dev.token })).status).toBe(200);
  });

  it("run scope cannot GET; worker scope can", async () => {
    const run = await makeDevice("run");
    for (const p of ["sections", "projects", "columns"]) {
      expect((await call("GET", `/v1/${p}`, { token: run.token })).status, p).toBe(403);
    }
    const worker = await makeDevice("worker");
    for (const p of ["sections", "projects", "columns"]) {
      expect((await call("GET", `/v1/${p}`, { token: worker.token })).status, p).toBe(200);
    }
  });

  it("bad runner names are 422 and name the field", async () => {
    const owner = await makeDevice("owner");
    const cases: [string, Rec][] = [
      ["default_runner", { default_runner: "-x" }],
      ["runner_config", { runner_config: { "-x": { model: "m" } } }],
      ["checks", { checks: { "-x": "pytest" } }],
    ];
    for (const [field, extra] of cases) {
      const res = await call("POST", "/v1/projects", { token: owner.token, body: { id: "bad-" + field.replace("_", "-"), label: "B", ...extra } });
      expect(res.status, field).toBe(422);
      const err = (await res.json()) as { error: string; message: string };
      expect(err.error).toBe("rejected");
      expect(err.message.startsWith(field)).toBe(true);
    }
    await call("POST", "/v1/projects", { token: owner.token, body: { id: "ok-p", label: "Ok" } });
    const patch = await call("PATCH", "/v1/projects/ok-p", { token: owner.token, body: { default_runner: "-x" } });
    expect(patch.status).toBe(422);
    expect((await get(owner.token, "projects", "projects")).some((p) => String(p.id).startsWith("bad-"))).toBe(false);
  });

  it("an unknown limit key or a bad limit value is 422", async () => {
    const owner = await makeDevice("owner");
    for (const limits of [{ turbo: 1 }, { timeout_min: 0 }, { timeout_min: 1.5 }, { runs_per_day: -1 }, { max_attempts: "3" }, []]) {
      const res = await call("POST", "/v1/projects", { token: owner.token, body: { id: "lim", label: "L", limits } });
      expect(res.status, JSON.stringify(limits)).toBe(422);
    }
    const ok = await call("POST", "/v1/projects", { token: owner.token, body: { id: "lim", label: "L", limits: { runs_per_day: 0 } } });
    expect(ok.status).toBe(201);
    const bad = await call("PATCH", "/v1/projects/lim", { token: owner.token, body: { limits: { nope: 1 } } });
    expect(bad.status).toBe(422);
  });

  it("other bad input is 422", async () => {
    const owner = await makeDevice("owner");
    const post = (path: string, body: unknown) => call("POST", path, { token: owner.token, body });
    const sec = { id: "s-ok", label: "S", icon: "<path/>", color: "#000000" };
    for (const body of [
      { ...sec, color: "red" },
      { ...sec, id: "Bad Id" },
      { ...sec, id: "-lead" },
      { ...sec, label: "" },
      { ...sec, label: "x".repeat(257) },
      { ...sec, extra: 1 },
      { ...sec, rev: 5 },
      { ...sec, archived: 1 },
      { ...sec, order: 1.5 },
      { ...sec, icon: "x".repeat(2049) },
      { id: "s2", label: "S" },
      [],
    ]) {
      expect((await post("/v1/sections", body)).status, JSON.stringify(body).slice(0, 60)).toBe(422);
    }
    expect((await post("/v1/columns", { id: "c1", label: "C", stage: "nope", trigger: "manual" })).status).toBe(422);
    expect((await post("/v1/columns", { id: "c1", label: "C", stage: "run", trigger: "sometimes" })).status).toBe(422);
    expect((await post("/v1/projects", { id: "p1", label: "P", repo: 5 })).status).toBe(422);
    expect((await post("/v1/projects", { id: "p1", label: "P", color: "#12" })).status).toBe(422);
    const bad = await call("POST", "/v1/sections", { token: owner.token, headers: { "content-type": "application/json" } });
    expect(bad.status).toBe(422);
    expect((await get(owner.token, "sections", "sections")).some((s) => ["s-ok", "s2"].includes(String(s.id)))).toBe(false);
  });

  it("there is no DELETE route", async () => {
    const owner = await makeDevice("owner");
    for (const p of ["/v1/sections/todo", "/v1/projects/proj-a", "/v1/columns/run", "/v1/sections"]) {
      const res = await call("DELETE", p, { token: owner.token });
      expect(res.status, p).toBe(404);
    }
    expect((await get(owner.token, "sections", "sections")).some((s) => s.id === "todo")).toBe(true);
  });
});

describe("section id is immutable", () => {
  it("PATCH with a different id is 422; the same id is accepted", async () => {
    const owner = await makeDevice("owner");
    const res = await call("PATCH", "/v1/sections/idea", { token: owner.token, body: { id: "idea2", label: "X" } });
    expect(res.status).toBe(422);
    expect(((await res.json()) as { message: string }).message).toContain("id");
    const sections = await get(owner.token, "sections", "sections");
    expect(sections.find((s) => s.id === "idea")?.label).toBe("Idea");
    expect(sections.some((s) => s.id === "idea2")).toBe(false);
    const same = await call("PATCH", "/v1/sections/idea", { token: owner.token, body: { id: "idea", label: "Idea" } });
    expect(same.status).toBe(200);
  });

  it("an empty patch is 422", async () => {
    const owner = await makeDevice("owner");
    const res = await call("PATCH", "/v1/sections/idea", { token: owner.token, body: {} });
    expect(res.status).toBe(422);
  });
});
