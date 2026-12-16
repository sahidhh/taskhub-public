import { beforeAll, describe, expect, it } from "vitest";
import { call, makeDevice, type TestDevice } from "./helpers";

let owner: TestDevice;
const post = (body: unknown) => call("POST", "/v1/columns", { token: owner.token, body });
const patch = (id: string, body: unknown) => call("PATCH", `/v1/columns/${id}`, { token: owner.token, body });
const base = (id: string) => ({ id, label: id, stage: "plan", trigger: "manual" });

beforeAll(async () => {
  owner = await makeDevice("owner");
});

describe("U28 column on_success and on_failure", () => {
  it("create: unknown target is rejected", async () => {
    const res = await post({ ...base("ct-a"), on_success: "no-such-col" });
    expect(res.status).toBe(422);
    expect(((await res.json()) as { error: string }).error).toBe("rejected");
  });

  it("create: self reference is rejected", async () => {
    expect((await post({ ...base("ct-self"), on_failure: "ct-self" })).status).toBe(422);
  });

  it("create and patch: an existing other column is accepted, null clears", async () => {
    expect((await post({ ...base("ct-b"), on_success: "plan", on_failure: "review" })).status).toBe(201);
    expect((await patch("ct-b", { on_success: "done" })).status).toBe(200);
    expect((await patch("ct-b", { on_success: null })).status).toBe(200);
  });

  it("patch: unknown target and self reference are rejected, row unchanged", async () => {
    expect((await patch("ct-b", { on_failure: "ghost" })).status).toBe(422);
    expect((await patch("ct-b", { on_failure: "ct-b" })).status).toBe(422);
    const cols = (await (await call("GET", "/v1/columns", { token: owner.token })).json()) as { columns: Record<string, unknown>[] };
    expect(cols.columns.find((c) => c.id === "ct-b")!.on_failure).toBe("review");
  });
});
