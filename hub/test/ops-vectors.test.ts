// Replays every case of schema/vectors/ops.json against the local hub.
import { beforeAll, describe, expect, it } from "vitest";
import vectors from "../../schema/vectors/ops.json";
import { call, makeDevice, testEnv } from "./helpers";

const db = testEnv.DB;
type Answer = { op_id: string; status: string; result: unknown };
type Case = {
  name: string;
  scope: string;
  start_state: {
    tasks: Record<string, unknown>[];
    receipts: Record<string, Answer>;
    sections: string[];
    projects: string[];
    next_code: number;
  };
  ops: Record<string, unknown>[];
  expected_answers: Answer[];
};
const cases = (vectors as unknown as { cases: Case[] }).cases;

const sqlValue = (v: unknown) => {
  if (typeof v === "boolean") return v ? 1 : 0;
  if (Array.isArray(v)) return JSON.stringify(v); // canonical: [] stays "[]"
  return v;
};

async function seed(c: Case) {
  for (const t of ["changes", "outbox_receipts", "tasks", "projects"]) await db.prepare(`DELETE FROM ${t}`).run();
  await db.prepare(`UPDATE code_counter SET "next" = ?1 WHERE id = 1`).bind(c.start_state.next_code).run();
  for (const id of c.start_state.sections) {
    await db.prepare(`INSERT OR IGNORE INTO sections(id, label, icon, color, "order") VALUES(?1, ?1, '<path/>', '#000000', 99)`).bind(id).run();
  }
  for (const id of c.start_state.projects) {
    await db.prepare(`INSERT OR IGNORE INTO projects(id, label) VALUES(?1, ?1)`).bind(id).run();
  }
  for (const t of c.start_state.tasks) {
    const cols = Object.keys(t);
    await db
      .prepare(`INSERT INTO tasks(${cols.map((k) => `"${k}"`).join(",")}) VALUES(${cols.map((_, i) => `?${i + 1}`).join(",")})`)
      .bind(...cols.map((k) => sqlValue(t[k])))
      .run();
  }
  for (const r of Object.values(c.start_state.receipts)) {
    await db
      .prepare(`INSERT INTO outbox_receipts(op_id, device, nonce, status, result, at) VALUES(?1, 'seed', 'seed', ?2, ?3, 0)`)
      .bind(r.op_id, r.status, r.result === null ? null : JSON.stringify(r.result))
      .run();
  }
}

beforeAll(async () => {
  await db.prepare(`UPDATE meta SET value = 'live' WHERE "key" = 'mode'`).run(); // shadow blocking is tested elsewhere
});

describe("ops.json vectors", () => {
  it("has the 36 cases and covers all 7 reject reasons", () => {
    expect(cases.length).toBe(36);
    const statuses = new Set(cases.flatMap((c) => c.expected_answers.map((a) => a.status)));
    for (const r of (vectors as unknown as { reasons: string[] }).reasons) expect(statuses).toContain(`rejected:${r}`);
  });

  for (const c of cases) {
    it(c.name, async () => {
      await seed(c);
      const who = await makeDevice(c.scope === "freeze" ? "service:freeze" : c.scope);
      const res = await call("POST", "/v1/ops", { token: who.token, body: { ops: c.ops } });

      if (c.scope === "worker") {
        // A worker token cannot reach /ops at all: the scope gate answers 403 forbidden.
        expect(res.status).toBe(403);
        expect(c.expected_answers.every((a) => a.status === "rejected:forbidden")).toBe(true);
        return;
      }
      expect(res.status).toBe(200);
      const { answers } = (await res.json()) as { answers: Answer[] };
      expect(answers).toEqual(c.expected_answers);

      // A change row exists once for each answer that is ok and was not seeded; never for the others.
      for (const a of c.expected_answers) {
        const rows = (await db.prepare(`SELECT COUNT(*) AS n FROM changes WHERE op_id = ?1`).bind(a.op_id).first<{ n: number }>())!.n;
        const seeded = a.op_id in c.start_state.receipts;
        const op = c.ops.find((o) => o.op_id === a.op_id)!;
        // A create for a task that already exists answers ok and writes nothing.
        const existing = op.kind === "create" && c.start_state.tasks.some((t) => t.id === op.task);
        expect(rows, `${a.op_id} ${a.status}`).toBe(a.status === "ok" && !seeded && !existing ? 1 : 0);
      }
    });
  }
});
