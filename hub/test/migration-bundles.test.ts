import { env } from "cloudflare:workers";
import { describe, expect, it } from "vitest";

const db = (env as unknown as { DB: D1Database }).DB;

describe("migration 0003_plan_bundles", () => {
  it("applies after 0002 and the layout CHECK refuses tier4", async () => {
    const ins = (layout: string) =>
      db
        .prepare(
          `INSERT INTO plan_bundles(task_id, rev, layout, spec_path, manifest, total_bytes, sha256, pushed_at, pushed_by)
           VALUES('t-mig', 1, ?1, NULL, '{}', 0, 'x', 'now', 'dev')`,
        )
        .bind(layout)
        .run();
    await expect(ins("tier4")).rejects.toThrow(/CHECK/i);
    await ins("tier3");
    const cols = async (t: string) =>
      (await db.prepare(`SELECT name FROM pragma_table_info('${t}')`).all<{ name: string }>()).results.map((r) => r.name);
    expect(await cols("projects")).toContain("plan_dir");
    expect(await cols("devices")).toContain("model_pairs");
  });
});
