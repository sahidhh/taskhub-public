import { env } from "cloudflare:workers";
import { describe, expect, it } from "vitest";

const db = (env as unknown as { DB: D1Database }).DB;

type Info = { name: string; type: string; notnull: number; dflt_value: string | null };
const info = async (table: string) =>
  (
    await db
      .prepare(`SELECT name, type, "notnull", dflt_value FROM pragma_table_info('${table}')`)
      .all<Info>()
  ).results;

// column lists plus log_tail and base_sha.
const EXPECTED: Record<string, string[]> = {
  runs: [
    "id", "task_id", "op_id", "state", "result", "runner", "agent", "model", "project", "attempt",
    "lost", "epoch", "worker", "run_token_hash", "lease_until", "beat_at", "progress_at",
    "attempt_started", "started_at", "ended_at", "run_at", "snapshot", "started", "queued_at",
    "mode", "timeout_min", "stale_min", "day_cap", "refused_by", "branch", "pr_url", "fix_rounds",
    "answer", "reason", "log_tail", "base_sha", "phase",
  ],
  checkpoints: ["run_id", "n", "title", "state", "commit", "epoch", "at"],
  run_events: ["seq", "run_id", "epoch", "kind", "text", "at"],
};

const indexCols = async (n: string) =>
  (
    await db
      .prepare(`SELECT name FROM pragma_index_info('${n}') ORDER BY seqno`)
      .all<{ name: string }>()
  ).results.map((r) => r.name);

describe("migration 0002_runs", () => {
  it("applies on top of 0001: old and new tables exist", async () => {
    const names = (
      await db.prepare(`SELECT name FROM sqlite_master WHERE type='table'`).all<{ name: string }>()
    ).results.map((r) => r.name);
    for (const t of ["tasks", "changes", ...Object.keys(EXPECTED)]) expect(names).toContain(t);
  });

  for (const [table, want] of Object.entries(EXPECTED)) {
    it(`${table} has exactly the documented columns`, async () => {
      expect((await info(table)).map((c) => c.name)).toEqual(want);
    });
  }

  it("counters are NOT NULL DEFAULT 0", async () => {
    const runs = await info("runs");
    for (const n of ["epoch", "attempt", "lost", "fix_rounds", "started"]) {
      const c = runs.find((x) => x.name === n)!;
      expect(c.type, n).toBe("INTEGER");
      expect(c.notnull, n).toBe(1);
      expect(c.dflt_value, n).toBe("0");
    }
    expect(runs.find((x) => x.name === "state")!.notnull).toBe(1);
  });

  it("indexes exist on the right columns", async () => {
    expect(await indexCols("idx_runs_state_run_at")).toEqual(["state", "run_at"]);
    expect(await indexCols("idx_run_events_run_id")).toEqual(["run_id"]);
    expect(await indexCols("idx_runs_op_id")).toEqual(["op_id"]);
    const pk = (
      await db
        .prepare(`SELECT name FROM pragma_table_info('checkpoints') WHERE pk > 0 ORDER BY pk`)
        .all<{ name: string }>()
    ).results.map((r) => r.name);
    expect(pk).toEqual(["run_id", "n"]);
  });

  it("a duplicate runs.op_id fails", async () => {
    await db.prepare(`INSERT INTO runs(id, op_id, state) VALUES('r1', 'op1', 'queued')`).run();
    await expect(
      db.prepare(`INSERT INTO runs(id, op_id, state) VALUES('r2', 'op1', 'queued')`).run(),
    ).rejects.toThrow(/UNIQUE/i);
    await db.prepare(`DELETE FROM runs`).run();
  });

  it("refused_by defaults to []", async () => {
    await db.prepare(`INSERT INTO runs(id, op_id, state) VALUES('r3', 'op3', 'queued')`).run();
    const row = await db.prepare(`SELECT refused_by, started FROM runs WHERE id='r3'`).first<{
      refused_by: string;
      started: number;
    }>();
    expect(row!.refused_by).toBe("[]");
    expect(row!.started).toBe(0);
    await db.prepare(`DELETE FROM runs`).run();
  });

  it("checkpoints PK (run_id, n) rejects a duplicate; run_events seq auto-increments", async () => {
    await db.prepare(`INSERT INTO checkpoints(run_id, n) VALUES('r', 1)`).run();
    await expect(db.prepare(`INSERT INTO checkpoints(run_id, n) VALUES('r', 1)`).run()).rejects.toThrow(
      /UNIQUE|PRIMARY/i,
    );
    await db.prepare(`INSERT INTO run_events(run_id, kind) VALUES('r', 'state')`).run();
    await db.prepare(`INSERT INTO run_events(run_id, kind) VALUES('r', 'state')`).run();
    const seqs = (await db.prepare(`SELECT seq FROM run_events ORDER BY seq`).all<{ seq: number }>())
      .results.map((r) => r.seq);
    expect(seqs[1]).toBe(seqs[0] + 1);
    await db.prepare(`DELETE FROM checkpoints`).run();
    await db.prepare(`DELETE FROM run_events`).run();
  });

  it("runs.base_sha and log_tail exist and are nullable TEXT", async () => {
    const runs = await info("runs");
    for (const n of ["base_sha", "log_tail"]) {
      const c = runs.find((x) => x.name === n)!;
      expect(c.type).toBe("TEXT");
      expect(c.notnull).toBe(0);
    }
  });

  it("runs.phase is NOT NULL DEFAULT 'run'", async () => {
    const runs = await info("runs");
    const c = runs.find((x) => x.name === "phase")!;
    expect(c.type).toBe("TEXT");
    expect(c.notnull).toBe(1);
    expect(c.dflt_value).toBe("'run'");
    await db.prepare(`INSERT INTO runs(id, op_id, state) VALUES('r-phase', 'op-phase', 'queued')`).run();
    const row = await db.prepare(`SELECT phase FROM runs WHERE id='r-phase'`).first<{ phase: string }>();
    expect(row!.phase).toBe("run");
    await db.prepare(`DELETE FROM runs WHERE id='r-phase'`).run();
  });
});
