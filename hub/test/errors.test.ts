import { SELF } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import { ERROR_STATUS, REJECT_REASONS, errorBody, errorResponse } from "../src/errors";
import errorsVector from "../../schema/vectors/errors.json";
import ops from "../../schema/vectors/ops.json";

describe("errors.json", () => {
  it("ERROR_STATUS equals the vector for every code", () => {
    expect({ ...ERROR_STATUS }).toEqual(errorsVector);
  });

  it("has the 12 codes of the route table", () => {
    expect(Object.keys(errorsVector).sort()).toEqual(
      [
        "cap_reached", "conflict", "forbidden", "not_found", "not_ready", "not_running", "read_only",
        "rejected", "stale_epoch", "too_large", "unauthorized", "upgrade_required",
      ].sort(),
    );
  });

  it.each(Object.entries(errorsVector))("errorResponse(%s) uses status %i", async (code, status) => {
    if (code === "cap_reached") {
      expect(() => errorResponse("cap_reached", "x")).toThrow();
      return;
    }
    const res = errorResponse(code as keyof typeof ERROR_STATUS, "a message");
    expect(res.status).toBe(status);
    expect(res.headers.get("content-type")).toContain("application/json");
    expect(await res.json()).toEqual({ error: code, message: "a message" });
  });
});

describe("error shape", () => {
  it("adds current only when given, and keeps null and false", async () => {
    expect(errorBody("conflict", "m")).toEqual({ error: "conflict", message: "m" });
    expect("current" in errorBody("conflict", "m")).toBe(false);
    for (const current of [null, false, 0, "", { text: "hub", rev: 3 }]) {
      const res = errorResponse("conflict", "m", current);
      expect(res.status).toBe(409);
      expect(await res.json()).toEqual({ error: "conflict", message: "m", current });
    }
  });

  it("a request-level error is not a per-op answer", () => {
    for (const reason of REJECT_REASONS) expect(Object.keys(errorsVector)).not.toContain(`rejected:${reason}`);
  });
});

describe("reject reasons", () => {
  it("equal the reasons in ops.json", () => {
    expect([...REJECT_REASONS]).toEqual(ops.reasons);
  });

  it("every reason has an ops vector", () => {
    const statuses = new Set(ops.cases.flatMap((c) => c.expected_answers.map((a) => a.status)));
    for (const reason of REJECT_REASONS) expect(statuses.has(`rejected:${reason}`)).toBe(true);
    expect(statuses.has("ok")).toBe(true);
    expect(statuses.has("conflict")).toBe(true);
  });
});

describe("existing 404 body", () => {
  it("still matches the error shape and the not_found status", async () => {
    const res = await SELF.fetch("http://x/v1/nope");
    expect(res.status).toBe(ERROR_STATUS.not_found);
    const body = (await res.json()) as { error: string; message: string };
    expect(body.error).toBe("not_found");
    expect(typeof body.message).toBe("string");
  });
});
