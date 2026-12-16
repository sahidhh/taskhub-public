import { describe, expect, it } from "vitest";
import { columnAfter } from "../src/logic/columns";
import { parsePlan } from "../src/logic/plan";
import { readyCheck, type ReadyInput } from "../src/logic/ready";
import { resolveTriple } from "../src/logic/resolve";
import { canMove, RUN_STATES, TERMINAL, type Cause, type RunState } from "../src/logic/states";
import vectors from "../../schema/vectors/runs.json";

type V = {
  plan: { name: string; input: string; steps: unknown[]; errors: string[] }[];
  ready: { name: string; input: ReadyInput; ok: boolean; reasons: string[]; queued_reason: string | null }[];
  resolve: { name: string; task: any; project: any; override: any; scope: string; expect: unknown }[];
  columns: { name: string; result: string; column: string | null; expect: string | null }[];
  states: { name: string; from: RunState | null; to: RunState; cause: Cause; allowed: boolean }[];
};
const v = vectors as unknown as V;

describe("plan vectors", () => {
  it.each(v.plan.map((c) => [c.name, c] as const))("%s", (_n, c) => {
    expect(parsePlan(c.input)).toEqual({ steps: c.steps, errors: c.errors });
  });
});

describe("ready vectors", () => {
  it.each(v.ready.map((c) => [c.name, c] as const))("%s", (_n, c) => {
    expect(readyCheck(c.input)).toEqual({ ok: c.ok, reasons: c.reasons, queued_reason: c.queued_reason });
  });

  it("covers each of the 8 rules failing alone", () => {
    for (const rule of ["rule 1", "rule 2", "rule 3", "rule 4", "rule 5", "rule 6", "rule 7", "rule 8"]) {
      const alone = v.ready.filter((c) => c.name.startsWith(rule) && !c.ok && c.reasons.length === 1);
      expect(alone.length, rule).toBeGreaterThanOrEqual(1);
    }
  });

  it("covers private, undone blocker and key-like cases", () => {
    const names = v.ready.map((c) => c.name).join("|");
    expect(names).toContain("private task");
    expect(names).toContain("undone blocker passes with queued reason");
    expect(names).toContain("key-like string in spec");
  });

  it("an undone blocker passes and a key-like spec fails", () => {
    const blocker = v.ready.find((c) => c.name.includes("undone blocker"))!;
    expect(blocker.ok).toBe(true);
    expect(blocker.queued_reason).toBe("waiting for #176");
    expect(v.ready.find((c) => c.name.includes("key-like string in spec"))!.reasons).toEqual(["key_like"]);
  });
});

describe("resolve vectors", () => {
  it.each(v.resolve.map((c) => [c.name, c] as const))("%s", (_n, c) => {
    expect(resolveTriple(c.task, c.project, c.override, c.scope)).toEqual(c.expect);
  });

  it("covers the runner-change rule and the device model override", () => {
    const names = v.resolve.map((c) => c.name).join("|");
    expect(names).toContain("runner change drops task agent and model");
    expect(names).toContain("device model override is forbidden");
  });
});

describe("column vectors", () => {
  it.each(v.columns.map((c) => [c.name, c] as const))("%s", (_n, c) => {
    expect(columnAfter(c.result, c.column)).toBe(c.expect);
  });

  it("covers manual-move-wins and cancel-from-Run to Ready", () => {
    const names = v.columns.map((c) => c.name).join("|");
    expect(names).toContain("manual move wins");
    expect(v.columns.find((c) => c.name === "cancel from run goes to ready")!.expect).toBe("ready");
  });
});

describe("state vectors", () => {
  it.each(v.states.map((c) => [c.name, c] as const))("%s", (_n, c) => {
    expect(canMove(c.from, c.to, c.cause)).toBe(c.allowed);
  });

  it("terminal states have no way out", () => {
    const causes = [...new Set(v.states.map((s) => s.cause))] as Cause[];
    for (const from of TERMINAL) {
      for (const to of RUN_STATES) {
        for (const cause of causes) expect(canMove(from, to, cause)).toBe(false);
      }
    }
  });

  it("failed allows only human recovery causes to queued and refuses worker/system causes", () => {
    const refusedCauses: Cause[] = [
      "claim", "release", "ask", "answer", "accept", "reject", "cancel", "timeout", "lease_expired",
    ];
    for (const to of RUN_STATES) {
      for (const cause of refusedCauses) {
        expect(canMove("failed", to, cause), `failed -> ${to} via ${cause}`).toBe(false);
      }
    }
    for (const cause of ["resume", "merge", "split"] as const) {
      expect(canMove("failed", "queued", cause)).toBe(true);
    }
  });
});
