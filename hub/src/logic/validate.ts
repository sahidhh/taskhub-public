// Validate a task record or one `set` op value.
// Same rules as cli/validate.py. Both pass schema/vectors/validation.json.
// Enums, limits and the set-field list come from the generated constants.
import {
  ENUMS,
  FIELDS,
  LIMITS,
  KEY_LIKE_NAME_REGEX,
  NAME_REGEX,
  REQUIRED_FIELDS,
  SET_FIELDS,
} from "../generated/schema";

import { isBundleName } from "./bundle";

export type ErrorCode = "invalid" | "too_large" | "invalid_field";

export const PATTERNS = {
  ulid: "^[0-9A-HJKMNP-TV-Z]{26}$",
  iso_ms_z: "^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}\\.\\d{3}Z$",
  date: "^\\d{4}-\\d{2}-\\d{2}$",
  utc_datetime: "^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}(\\.\\d{1,3})?Z$",
} as const;

const RX = Object.fromEntries(
  Object.entries(PATTERNS).map(([k, v]) => [k, new RegExp(v)]),
) as Record<keyof typeof PATTERNS, RegExp>;
const NAME_RX = new RegExp(NAME_REGEX);
const NAME_KEY_RX = new RegExp(KEY_LIKE_NAME_REGEX);

// Spec branch rule (spec-branch-plan, Reserved / Protected Branch Rule). The worker also rejects the project base branch.
const BRANCH_RX = /^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$/;
const RESERVED_BRANCHES = new Set(["main", "master", "HEAD"]);
export const isValidSpecBranch = (v: unknown): boolean =>
  typeof v === "string" &&
  BRANCH_RX.test(v) &&
  !v.includes("..") && !v.includes("//") && !v.includes("/.") && !v.includes("@{") &&
  !v.endsWith(".") && !v.endsWith("/") && !v.endsWith(".lock") &&
  !RESERVED_BRANCHES.has(v) && !v.startsWith("impl/");
export const isValidSpecPath = (v: unknown): boolean =>
  typeof v === "string" && isBundleName(v) && !NAME_KEY_RX.test(v);

// Kind per task field. A test keeps this table equal to the generated FIELDS.
export const KINDS: Record<string, string> = {
  id: "ulid", code: "code", name: "name",
  status: "enum", section: "ref", priority: "enum", size: "enum", profile: "enum",
  due: "due", remind: "remind", on_deck: "bool",
  done_when: "text", next_action: "text", last_worked: "last_worked",
  completed_on: "date", created: "iso", updated: "iso", notion_id: "text",
  project: "ref", inbox: "bool", private: "bool", deleted_at: "iso_null",
  delegate: "delegate", runner: "ref", agent: "text", model: "text", column: "ref",
  run_at: "iso_null", blocked_by: "ulids", checks: "refs",
  spec_branch: "spec_branch", spec_path: "spec_path",
  body: "body", body_rev: "nonneg", rev: "pos",
};

const kindKeys = Object.keys(KINDS).sort().join(",");
const fieldKeys = [...FIELDS].sort().join(",");
if (kindKeys !== fieldKeys) {
  throw new Error("validate.ts KINDS is out of step with schema/gen.py output");
}

const encoder = new TextEncoder();
const nbytes = (s: string) => encoder.encode(s).length;
const nchars = (s: string) => [...s].length; // code points, like Python len()
const isInt = (v: unknown): v is number => typeof v === "number" && Number.isInteger(v);
const match = (name: keyof typeof PATTERNS, v: unknown) => typeof v === "string" && RX[name].test(v);
const isNameRef = (v: unknown) => typeof v === "string" && NAME_RX.test(v);

const listOk = (items: unknown, itemOk: (i: unknown) => boolean) =>
  Array.isArray(items) && items.every(itemOk) && new Set(items).size === items.length;

const canonical = (items: string[]) => JSON.stringify([...new Set(items)].sort());

type Result = ErrorCode | null;

function check(field: string, kind: string, v: unknown, asText: boolean): Result {
  switch (kind) {
    case "ulid":
      return match("ulid", v) ? null : "invalid";
    case "code":
      return v === null || (isInt(v) && v >= 1) ? null : "invalid";
    case "name":
      if (typeof v !== "string" || v.length === 0) return "invalid";
      return nchars(v) > LIMITS.nameChars ? "too_large" : null;
    case "enum":
      return v === null ||
        (typeof v === "string" &&
          (ENUMS as unknown as Record<string, readonly string[]>)[field].includes(v))
        ? null
        : "invalid";
    case "ref":
      return v === null || isNameRef(v) ? null : "invalid";
    case "due":
      return v === null || match("date", v) || match("utc_datetime", v) ? null : "invalid";
    case "remind":
      return v === null || match("utc_datetime", v) ? null : "invalid";
    case "last_worked":
      return v === null || match("iso_ms_z", v) || match("date", v) ? null : "invalid";
    case "date":
      return v === null || match("date", v) ? null : "invalid";
    case "iso":
      return match("iso_ms_z", v) ? null : "invalid";
    case "iso_null":
      return v === null || match("iso_ms_z", v) ? null : "invalid";
    case "bool":
      return typeof v === "boolean" ? null : "invalid";
    case "spec_branch":
      return v === null || isValidSpecBranch(v) ? null : "invalid";
    case "spec_path":
      return v === null || isValidSpecPath(v) ? null : "invalid";
    case "delegate":
      return v === null || v === true ? null : "invalid";
    case "text":
      if (v === null) return null;
      if (typeof v !== "string") return "invalid";
      return nbytes(v) > LIMITS.textBytes ? "too_large" : null;
    case "body":
      if (typeof v !== "string") return "invalid";
      return nbytes(v) > LIMITS.bodyBytes ? "too_large" : null;
    case "nonneg":
      return isInt(v) && v >= 0 ? null : "invalid";
    case "pos":
      return isInt(v) && v >= 1 ? null : "invalid";
    case "ulids":
    case "refs": {
      const itemOk = kind === "ulids" ? (i: unknown) => match("ulid", i) : isNameRef;
      let items: unknown = v;
      if (asText) {
        if (typeof v !== "string") return "invalid";
        try {
          items = JSON.parse(v);
        } catch {
          return "invalid";
        }
        if (!listOk(items, itemOk) || v !== canonical(items as string[])) return "invalid";
        return null;
      }
      return listOk(items, itemOk) ? null : "invalid";
    }
    default:
      throw new Error(`unknown kind ${kind}`);
  }
}

export function validateTask(record: unknown): ErrorCode[] {
  if (typeof record !== "object" || record === null || Array.isArray(record)) return ["invalid"];
  const errors = new Set<ErrorCode>();
  const rec = record as Record<string, unknown>;
  for (const key of Object.keys(rec)) {
    if (!Object.hasOwn(KINDS, key)) errors.add("invalid_field");
  }
  for (const key of REQUIRED_FIELDS) {
    if (!Object.hasOwn(rec, key)) errors.add("invalid");
  }
  for (const [key, value] of Object.entries(rec)) {
    if (Object.hasOwn(KINDS, key)) {
      const code = check(key, KINDS[key], value, false);
      if (code) errors.add(code);
    }
  }
  return [...errors].sort();
}

/** Validate the `new` (or `old`) value of a `set` op for `field`. */
export function validateField(field: unknown, value: unknown): ErrorCode[] {
  if (typeof field !== "string" || !(SET_FIELDS as readonly string[]).includes(field)) {
    return ["invalid_field"];
  }
  const code = check(field, KINDS[field], value, true);
  return code ? [code] : [];
}
