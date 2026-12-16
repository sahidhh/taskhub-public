import { describe, expect, it } from "vitest";
import * as consts from "../src/generated/schema";
import { KINDS, PATTERNS, validateField, validateTask } from "../src/logic/validate";
import task from "../../schema/task.schema.json";
import vectors from "../../schema/vectors/validation.json";

type Case = {
  name: string;
  kind: "task" | "field";
  input: unknown;
  valid: boolean;
  errors: string[];
};
const cases = (vectors as unknown as { cases: Case[] }).cases;

function run(c: Case): string[] {
  if (c.kind === "task") return validateTask(c.input);
  const { field, value } = c.input as { field: unknown; value: unknown };
  return validateField(field, value);
}

describe("validation vectors", () => {
  it.each(cases.map((c) => [c.name, c] as const))("%s", (_name, c) => {
    const errors = run(c);
    expect(errors).toEqual(c.errors);
    expect(errors.length === 0).toBe(c.valid);
  });

  it("has at least two invalid cases per error code", () => {
    const counts: Record<string, number> = {};
    for (const c of cases) {
      if (!c.valid) for (const e of c.errors) counts[e] = (counts[e] ?? 0) + 1;
    }
    for (const code of ["invalid", "too_large", "invalid_field"]) {
      expect(counts[code]).toBeGreaterThanOrEqual(2);
    }
  });

  it("error lists are sorted and unique", () => {
    for (const c of cases) expect(c.errors).toEqual([...new Set(c.errors)].sort());
  });
});

describe("validate.ts tables", () => {
  it("KINDS covers every generated field", () => {
    expect(Object.keys(KINDS).sort()).toEqual([...consts.FIELDS].sort());
  });

  it("PATTERNS equal the JSON schema", () => {
    const defs = task.$defs as unknown as Record<string, { pattern: string }>;
    for (const [name, pattern] of Object.entries(PATTERNS)) {
      expect(defs[name].pattern).toBe(pattern);
    }
  });

  it("a prototype key is an unknown field", () => {
    expect(validateField("constructor", "x")).toEqual(["invalid_field"]);
    expect(validateTask({ id: "x", toString: 1 })).toContain("invalid_field");
  });
});
