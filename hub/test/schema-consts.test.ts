import { expect, it } from "vitest";
import * as consts from "../src/generated/schema";
import limits from "../../schema/limits.json";
import records from "../../schema/records.schema.json";
import task from "../../schema/task.schema.json";
import writeTable from "../../schema/write_table.json";
import keyLikeVectors from "../../schema/vectors/key_like.json";

const nonNull = (xs: readonly (string | null)[]) => xs.filter((x) => x !== null);

it("enums equal the JSON schema", () => {
  const props = task.properties as unknown as Record<string, { enum: (string | null)[] }>;
  for (const field of ["status", "priority", "size", "profile"] as const) {
    expect([...consts.ENUMS[field]]).toEqual(nonNull(props[field].enum));
  }
  expect([...consts.ENUMS.section_seed]).toEqual(task.$defs.section_seed_ids.enum);
  const col = records.$defs.column.properties;
  expect([...consts.ENUMS.column_stage]).toEqual(col.stage.enum);
  expect([...consts.ENUMS.column_trigger]).toEqual(col.trigger.enum);
});

it("fields and write table equal the JSON files", () => {
  expect([...consts.FIELDS]).toEqual(Object.keys(task.properties));
  expect([...consts.REQUIRED_FIELDS]).toEqual(task.required);
  expect([...consts.SCOPES]).toEqual(writeTable.scopes);
  expect(consts.WRITE_TABLE.map((e) => e.field)).toEqual(writeTable.fields.map((e) => e.field));
  expect([...consts.SET_FIELDS]).toEqual(
    writeTable.fields.filter((e) => e.path === "set").map((e) => e.field),
  );
  expect([...consts.OFFLINE_FIELDS]).toEqual(
    writeTable.fields.filter((e) => e.offline).map((e) => e.field),
  );
  const model = consts.WRITE_TABLE.find((e) => e.field === "model");
  expect(model?.scopes).toEqual(["owner"]);
});

it("PLAN_LAYOUTS is a top-level constant, not a LIMITS entry", () => {
  expect([...consts.PLAN_LAYOUTS]).toEqual(["tier2", "tier3"]);
  expect([...consts.PLAN_LAYOUTS]).toEqual(limits.plan_layouts);
  expect(Object.keys(consts.LIMITS)).not.toContain("PLAN_LAYOUTS");
});

it("spec_branch and spec_path are online-only set fields frozen runs may write", () => {
  for (const field of ["spec_branch", "spec_path"]) {
    const e = consts.WRITE_TABLE.find((w) => w.field === field);
    expect(e?.path).toBe("set");
    expect(e?.scopes).toEqual(["owner", "device", "web"]);
    expect(e?.offline).toBe(false);
    expect(e?.freeze).toBe(true);
  }
});

it("limits equal the JSON file", () => {
  expect(consts.SCHEMA_VERSION).toBe(limits.schema_version);
  expect(consts.LIMITS.opsPerRequest).toBe(limits.ops_per_request);
  expect(consts.LIMITS.nameChars).toBe(limits.name_chars);
  expect(consts.LIMITS.textBytes).toBe(limits.text_bytes);
  expect(consts.LIMITS.bodyBytes).toBe(limits.body_bytes);
  expect(consts.LIMITS.docBytes).toBe(limits.doc_bytes);
  expect(consts.LIMITS.noteBytes).toBe(limits.note_bytes);
  expect(consts.LIMITS.specPlusPlanBytes).toBe(limits.spec_plus_plan_bytes);
  expect(consts.LIMITS.planMaxSteps).toBe(limits.plan_max_steps);
  expect(consts.LIMITS.receiptDays).toBe(limits.receipt_days);
  expect(consts.LIMITS.outboxMaxAgeDays).toBe(limits.outbox_max_age_days);
  expect(consts.LIMITS.planBundleBytes).toBe(262144);
  expect(consts.LIMITS.planBundleFiles).toBe(64);
  expect(consts.LIMITS.planPathChars).toBe(160);
  expect(consts.PAGE).toEqual(limits.page);
  expect(consts.NAME_REGEX).toBe(limits.name_regex);
  expect(consts.KEY_LIKE_REGEX).toBe(limits.key_like_regex);
});

it("the regex constants compile in JavaScript", () => {
  expect(new RegExp(consts.NAME_REGEX).test("runner-a")).toBe(true);
  expect(new RegExp(consts.NAME_REGEX).test("-bad")).toBe(false);
  const keyLike = new RegExp(consts.KEY_LIKE_REGEX);
  for (const row of keyLikeVectors.rows) expect(keyLike.test(row.text), row.name).toBe(row.flagged);
});

const HEX32_ALONE = "(?<![A-Za-z0-9_])[A-Fa-f0-9]{32,39}(?![A-Za-z0-9_])";

it("the hex32 alternative alone skips hex40 and hex64 and is linear on 60 KB runs", () => {
  expect(consts.KEY_LIKE_REGEX).toContain(HEX32_ALONE);
  const alone = new RegExp(HEX32_ALONE);
  expect(alone.test("d41d8cd98f00b204e9800998ecf8427e")).toBe(true);
  expect(alone.test("a".repeat(33))).toBe(true);
  expect(alone.test("a".repeat(39))).toBe(true);
  expect(alone.test("a".repeat(40))).toBe(false);
  expect(alone.test("0123456789abcdef".repeat(4))).toBe(false);
  const full = new RegExp(consts.KEY_LIKE_REGEX);
  for (const run of ["a".repeat(61440), "aB1".repeat(20480), "0123456789abcdef".repeat(3840)]) {
    for (const rx of [alone, full]) {
      const t0 = performance.now();
      rx.test(run);
      expect(performance.now() - t0).toBeLessThan(300);
    }
  }
});
