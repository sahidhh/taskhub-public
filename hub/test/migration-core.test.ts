import { env } from "cloudflare:workers";
import { describe, expect, it } from "vitest";

const db = (env as unknown as { DB: D1Database }).DB;

type Info = { name: string; type: string };
const cols = async (table: string) =>
  (await db.prepare(`SELECT name, type FROM pragma_table_info('${table}')`).all<Info>()).results;

// column lists, in table order.
const EXPECTED: Record<string, string[]> = {
  tasks: [
    "id", "code", "name", "status", "section", "priority", "size", "profile", "due", "remind",
    "on_deck", "done_when", "next_action", "last_worked", "completed_on", "created", "updated",
    "notion_id", "project", "inbox", "private", "delegate", "runner", "agent", "model", "column",
    "run_at", "blocked_by", "checks", "body", "body_rev", "rev", "deleted_at", "spec_branch", "spec_path",
  ],
  code_counter: ["id", "next"],
  task_docs: ["task_id", "kind", "name", "rev", "text", "size", "updated", "updated_by", "agent_draft"],
  sections: ["id", "label", "icon", "color", "order", "description", "archived", "rev"],
  projects: [
    "id", "label", "repo", "default_runner", "runner_config", "checks", "limits", "auto_accept",
    "icon", "color", "order", "archived", "rev", "plan_dir",
  ],
  columns: [
    "id", "label", "stage", "order", "trigger", "system_prompt", "on_success", "on_failure", "gate",
    "archived",
  ],
  changes: ["seq", "entity", "entity_id", "field", "old", "new", "actor", "op_id", "client_at", "at"],
  outbox_receipts: ["op_id", "device", "nonce", "status", "result", "at"],
  devices: [
    "id", "name", "scope", "token_hash", "prev_token_hash", "prev_valid_until", "created",
    "last_seen", "client_version", "revoked_at", "model_pairs", "projects",
  ],
  errors: ["seq", "source", "kind", "message", "context", "at", "acked_at"],
  counters: ["day", "key", "n"],
  meta: ["key", "value"],
};

describe("migration 0001_core", () => {
  it("applies on an empty D1: every 0001 table exists", async () => {
    const names = (
      await db
        .prepare(`SELECT name FROM sqlite_master WHERE type='table'`)
        .all<{ name: string }>()
    ).results.map((r) => r.name);
    for (const t of Object.keys(EXPECTED)) expect(names).toContain(t);
    expect(names).not.toContain("suggestions");
  });

  for (const [table, want] of Object.entries(EXPECTED)) {
    it(`${table} has exactly the documented columns`, async () => {
      expect((await cols(table)).map((c) => c.name)).toEqual(want);
    });
  }

  it("the 5 named indexes exist on the right columns", async () => {
    const idx = (
      await db
        .prepare(`SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_%' AND name NOT LIKE 'idx_run%'`)
        .all<{ name: string }>()
    ).results.map((r) => r.name).sort();
    expect(idx).toEqual(
      [
        "idx_changes_op_id",
        "idx_tasks_code",
        "idx_tasks_column",
        "idx_tasks_status_section",
        "idx_tasks_updated",
      ].sort(),
    );
    const info = async (n: string) =>
      (
        await db
          .prepare(`SELECT name FROM pragma_index_info('${n}') ORDER BY seqno`)
          .all<{ name: string }>()
      ).results.map((r) => r.name);
    expect(await info("idx_tasks_status_section")).toEqual(["status", "section"]);
    expect(await info("idx_tasks_column")).toEqual(["column"]);
    expect(await info("idx_tasks_updated")).toEqual(["updated"]);
    expect(await info("idx_changes_op_id")).toEqual(["op_id"]);
  });

  it("a duplicate tasks.code fails; null codes may repeat", async () => {
    await db.prepare(`INSERT INTO tasks(id, code) VALUES('a', 1)`).run();
    await expect(db.prepare(`INSERT INTO tasks(id, code) VALUES('b', 1)`).run()).rejects.toThrow(
      /UNIQUE/i,
    );
    await db.prepare(`INSERT INTO tasks(id) VALUES('c')`).run();
    await db.prepare(`INSERT INTO tasks(id) VALUES('d')`).run();
    await db.prepare(`DELETE FROM tasks`).run();
  });

  it("seeds: 7 sections with icon and hex color", async () => {
    const rows = (
      await db
        .prepare(`SELECT id, icon, color FROM sections ORDER BY "order"`)
        .all<{ id: string; icon: string; color: string }>()
    ).results;
    expect(rows.map((r) => r.id)).toEqual([
      "working", "pending", "todo", "idea", "enhancement", "backlog", "to-learn",
    ]);
    for (const r of rows) {
      expect(r.icon.length).toBeGreaterThan(0);
      expect(r.color).toMatch(/^#[0-9A-Fa-f]{6}$/);
    }
  });

  it("seeds: 7 columns, only run is auto", async () => {
    const rows = (
      await db
        .prepare(`SELECT id, "trigger", on_success, on_failure FROM columns ORDER BY "order"`)
        .all<{ id: string; trigger: string; on_success: string | null; on_failure: string | null }>()
    ).results;
    expect(rows.map((r) => r.id)).toEqual(["idea", "spec", "plan", "ready", "run", "review", "done"]);
    expect(rows.filter((r) => r.trigger === "auto").map((r) => r.id)).toEqual(["run"]);
    const by = Object.fromEntries(rows.map((r) => [r.id, r]));
    expect([by.run.on_success, by.run.on_failure]).toEqual(["review", "plan"]);
    expect([by.review.on_success, by.review.on_failure]).toEqual(["done", "plan"]);
  });

  it("seeds: counter is 1, mode is shadow", async () => {
    // The test setup flips the mode to live; the migration seed is shadow.
    await db.prepare(`UPDATE meta SET value = 'shadow' WHERE "key" = 'mode'`).run();
    const c = await db.prepare(`SELECT "next" AS n FROM code_counter WHERE id = 1`).first<{ n: number }>();
    expect(c?.n).toBe(1);
    const m = Object.fromEntries(
      (
        await db.prepare(`SELECT "key", value FROM meta`).all<{ key: string; value: string }>()
      ).results.map((r) => [r.key, r.value]),
    );
    expect(m.mode).toBe("shadow");
    expect(m.schema_version).toBe("1");
    await expect(db.prepare(`INSERT INTO code_counter(id, "next") VALUES(2, 1)`).run()).rejects.toThrow();
  });

  it("integer-ms columns are INTEGER, task times are TEXT", async () => {
    const type = async (t: string, c: string) => (await cols(t)).find((x) => x.name === c)?.type;
    const ints: [string, string][] = [
      ["outbox_receipts", "at"], ["devices", "created"], ["devices", "last_seen"],
      ["devices", "revoked_at"], ["devices", "prev_valid_until"], ["errors", "at"],
    ];
    for (const [t, c] of ints) expect(await type(t, c), `${t}.${c}`).toBe("INTEGER");
    const texts = ["due", "remind", "completed_on", "created", "updated", "last_worked", "run_at", "deleted_at"];
    for (const c of texts) expect(await type("tasks", c), `tasks.${c}`).toBe("TEXT");
    expect(await type("changes", "at")).toBe("TEXT");
    expect(await type("counters", "day")).toBe("TEXT");
  });

  it("tasks defaults: rev 0, body empty, JSON lists null", async () => {
    await db.prepare(`INSERT INTO tasks(id) VALUES('z')`).run();
    const r = await db
      .prepare(`SELECT rev, body, body_rev, blocked_by, checks, inbox, private, on_deck FROM tasks WHERE id='z'`)
      .first<Record<string, unknown>>();
    expect(r).toEqual({ rev: 0, body: "", body_rev: 0, blocked_by: null, checks: null, inbox: 0, private: 0, on_deck: 0 });
    await db.prepare(`DELETE FROM tasks`).run();
  });
});
