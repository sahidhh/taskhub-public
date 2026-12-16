import { beforeAll, describe, expect, it } from "vitest";
import { CHANGES_MAX_BYTES } from "../src/routes/changes";
import { isRestrictedService } from "../src/scopes";
import { call, makeDevice, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
type Json = Record<string, any>;
const SCOPES = ["service:calendar", "service:enrich", "service:freeze", "service:import", "service:export", "owner", "device", "web"];
const RESTRICTED = ["service:calendar", "service:enrich"];
const tok: Record<string, TestDevice> = {};
const get = async (path: string, scope: string) => {
  const res = await call("GET", path, { token: tok[scope].token });
  return { res, body: (await res.clone().json()) as Json };
};

async function addChange(entity: string, id: string, field: string | null, oldV: string | null, newV: string | null) {
  await db
    .prepare(`INSERT INTO changes(entity, entity_id, field, old, new, actor, at) VALUES(?1,?2,?3,?4,?5,'t','2026-11-11T00:00:00.000Z')`)
    .bind(entity, id, field, oldV, newV)
    .run();
}

beforeAll(async () => {
  for (const s of SCOPES) tok[s] = await makeDevice(s);
  await db.prepare(`DELETE FROM changes`).run();
  await db.prepare(`INSERT INTO projects(id, label, checks, "order", archived) VALUES('sp','SP','{"unit":"pytest -q"}', 99, 0)`).run().catch(() => {});
  await db
    .prepare(`INSERT INTO tasks(id, name, status, private, body, next_action, rev) VALUES('s-pub','Public','active',0,'pub body','call x',1),('s-priv','Secret','active',1,'private body zzz','secret next',1)`)
    .run();
  await addChange("task", "s-pub", "name", null, "Public");
  await addChange("task", "s-priv", "name", null, "Secret");
  await addChange("task", "s-pub", "body", "a", "pub body");
  await addChange("doc", "s-pub", "spec", null, "doc text");
  await addChange("doc", "s-priv", "spec", null, "private doc");
  await addChange("task", "s-pub", "create", null, '{"name":"Public","body":"create body text"}');
  await addChange("project", "sp", null, null, '{"label":"SP","checks":{"unit":"pytest -q"},"runner_config":{"k":"v"}}');
  await addChange("project", "sp", "checks", null, '{"unit":"pytest -q"}');
  await addChange("project", "sp", "runner_config", null, '{"k":"v"}');
  await addChange("project", "sp", "label", "A", "SP");
  await addChange("column", "sc", null, null, '{"label":"C","system_prompt":"secret prompt"}');
  await addChange("column", "sc", "system_prompt", null, "secret prompt");
  await addChange("column", "sc", "label", "A", "C");
});

describe("U2 service scopes and private tasks", () => {
  for (const s of SCOPES) {
    const restricted = RESTRICTED.includes(s);
    it(`${s}: list ${restricted ? "hides" : "shows"} private tasks`, async () => {
      const { body } = await get("/v1/tasks?limit=500", s);
      const ids = body.tasks.map((t: Json) => t.id);
      expect(ids).toContain("s-pub");
      expect(ids.includes("s-priv")).toBe(!restricted);
    });
    it(`${s}: search q ${restricted ? "does not match body text" : "matches body text"}`, async () => {
      const { body } = await get("/v1/tasks?q=zzz", s);
      expect(body.tasks.length).toBe(restricted ? 0 : 1);
    });
    it(`${s}: fields=body ${restricted ? "is rejected" : "works"}`, async () => {
      const { res } = await get("/v1/tasks?fields=body", s);
      expect(res.status).toBe(restricted ? 422 : 200);
    });
    it(`${s}: list ${restricted ? "hides" : "shows"} next_action, checks, blocked_by, notion_id`, async () => {
      const { body } = await get("/v1/tasks?limit=500", s);
      const pub = body.tasks.find((t: Json) => t.id === "s-pub");
      for (const f of ["next_action", "checks", "blocked_by", "notion_id"]) expect(f in pub).toBe(!restricted);
      if (!restricted) expect(pub.next_action).toBe("call x");
    });
    it(`${s}: search q ${restricted ? "does not match next_action" : "matches next_action"}`, async () => {
      const { body } = await get("/v1/tasks?q=call%20x", s);
      expect(body.tasks.length).toBe(restricted ? 0 : 1);
    });
    it(`${s}: fields=next_action ${restricted ? "is rejected" : "works"}`, async () => {
      const { res } = await get("/v1/tasks?fields=next_action", s);
      expect(res.status).toBe(restricted ? 422 : 200);
    });
    it(`${s}: change feed ${restricted ? "omits private rows and text" : "is complete"}`, async () => {
      const { body } = await get("/v1/changes?since=0", s);
      const rows = body.changes as Json[];
      const priv = rows.filter((r) => r.entity_id === "s-priv");
      expect(priv.length).toBe(restricted ? 0 : 2);
      const texty = rows.filter((r) => r.entity_id === "s-pub" && (r.entity === "doc" || r.field === "body"));
      expect(texty).toHaveLength(2);
      for (const r of texty) {
        if (restricted) expect([r.old, r.new]).toEqual([null, null]);
        else expect(r.new).not.toBeNull();
      }
      expect(rows.find((r) => r.field === "name" && r.entity_id === "s-pub")!.new).toBe("Public");
      const secrets = rows.filter(
        (r) =>
          (r.entity === "task" && r.field === "create") ||
          (r.entity === "project" && (r.field === null || r.field === "checks" || r.field === "runner_config")) ||
          (r.entity === "column" && (r.field === null || r.field === "system_prompt")),
      );
      expect(secrets).toHaveLength(6);
      for (const r of secrets) {
        if (restricted) expect([r.old, r.new]).toEqual([null, null]);
        else expect(r.new).not.toBeNull();
      }
      expect(rows.find((r) => r.entity === "project" && r.field === "label")!.new).toBe("SP");
      expect(rows.find((r) => r.entity === "column" && r.field === "label")!.new).toBe("C");
    });
  }

  it("calendar and enrich: projects and columns omit checks, runner_config, system_prompt", async () => {
    for (const s of SCOPES.filter((x) => x !== "service:import" && x !== "service:export")) {
      const p = (await get("/v1/projects", s)).body.projects.find((x: Json) => x.id === "sp");
      const c = (await get("/v1/columns", s)).body.columns[0];
      const hidden = RESTRICTED.includes(s);
      expect("checks" in p).toBe(!hidden);
      expect("runner_config" in p).toBe(!hidden);
      expect("system_prompt" in c).toBe(!hidden);
    }
  });

  it("GET /v1/tasks/:id is closed to service scopes with 403 (owner, device and web only)", async () => {
    expect((await get("/v1/tasks/s-priv", "owner")).res.status).toBe(200);
    expect((await get("/v1/tasks/s-priv", "device")).res.status).toBe(200);
    expect((await get("/v1/tasks/s-priv", "service:calendar")).res.status).toBe(403);
    expect((await get("/v1/tasks/s-pub", "service:enrich")).res.status).toBe(403);
  });

  it("isRestrictedService: every service scope except freeze, import, export", () => {
    for (const s of ["service:calendar", "service:enrich", "service:other", "service:foo"]) expect(isRestrictedService(s)).toBe(true);
    for (const s of ["service:freeze", "service:import", "service:export", "owner", "device", "web", undefined]) {
      expect(isRestrictedService(s)).toBe(false);
    }
  });
});

describe("U3 hidden rows and multibyte size", () => {
  it("next_since moves past private rows", async () => {
    await db.prepare(`DELETE FROM changes`).run();
    for (let i = 0; i < 5; i++) await addChange("task", "s-priv", "name", null, "Secret");
    const { body } = await get("/v1/changes?since=0", "service:calendar");
    expect(body.changes).toHaveLength(0);
    const max = (await db.prepare(`SELECT MAX(seq) AS m FROM changes`).first<{ m: number }>())!.m;
    expect(body.next_since).toBe(max);
  });

  it("counts UTF-8 bytes, not UTF-16 units", async () => {
    await db.prepare(`DELETE FROM changes`).run();
    const cjk = String.fromCharCode(0x4e2d).repeat(20000); // 60000 bytes, 20000 units
    for (let i = 0; i < 40; i++) await addChange("doc", "s-pub", "spec", null, cjk);
    const res = await call("GET", "/v1/changes?since=0&limit=1000", { token: tok.owner.token });
    const bytes = new TextEncoder().encode(await res.text()).length;
    expect(bytes).toBeLessThan(CHANGES_MAX_BYTES + 70000);
  });
});

describe("U3 change feed byte cap", () => {
  const big = "x".repeat(65536);
  beforeAll(async () => {
    await db.prepare(`DELETE FROM changes`).run();
    for (let i = 0; i < 40; i++) await addChange("doc", "s-pub", "spec", null, big);
  });

  it("caps the reply near 1 MiB, advances the cursor, and pages through every row", async () => {
    let since = 0;
    let total = 0;
    let pages = 0;
    for (;;) {
      const res = await call("GET", `/v1/changes?since=${since}&limit=1000`, { token: tok.owner.token });
      const text = await res.text();
      expect(text.length).toBeLessThan(CHANGES_MAX_BYTES + 70000);
      const b = JSON.parse(text) as { changes: Json[]; next_since: number };
      if (b.changes.length === 0) break;
      expect(b.next_since).toBe(b.changes[b.changes.length - 1].seq);
      expect(b.next_since).toBeGreaterThan(since);
      total += b.changes.length;
      since = b.next_since;
      pages++;
    }
    expect(total).toBe(40);
    expect(pages).toBeGreaterThan(1);
  });

  it("returns one row even when that row alone is over the cap", async () => {
    await db.prepare(`DELETE FROM changes`).run();
    await addChange("doc", "s-pub", "spec", null, "y".repeat(CHANGES_MAX_BYTES + 10));
    await addChange("doc", "s-pub", "spec", null, "z");
    const { body } = await get("/v1/changes?since=0", "owner");
    expect(body.changes).toHaveLength(1);
    expect(body.next_since).toBe(body.changes[0].seq);
  });
});
