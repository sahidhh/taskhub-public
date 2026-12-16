// @ts-expect-error Vite raw import; the workers test pool has no file system.
import wranglerText from "../wrangler.example.toml?raw";
import { afterEach, describe, expect, it } from "vitest";
import { setClock } from "../src/clock";
import { ROUTES } from "../src/scopes";
import { DEV, call, makeDevice, testEnv } from "./helpers";

afterEach(() => setClock(DEV, null));

describe("rotate with immediate", () => {
  const T0 = 2_000_000_000_000;

  it("immediate: true clears the grace window; the old token gets 401 at once", async () => {
    const owner = await makeDevice("owner", T0);
    const target = await makeDevice("device", T0);
    setClock(DEV, T0);
    const res = await call("POST", `/v1/devices/${target.id}/rotate`, { token: owner.token, body: { immediate: true } });
    expect(res.status).toBe(200);
    const fresh = (await res.json()) as { id: string; token: string };
    const row = await testEnv.DB.prepare(`SELECT prev_token_hash, prev_valid_until FROM devices WHERE id = ?1`)
      .bind(target.id)
      .first<{ prev_token_hash: string | null; prev_valid_until: number | null }>();
    expect(row).toEqual({ prev_token_hash: null, prev_valid_until: null });
    expect((await call("GET", "/v1/schema", { token: target.token })).status).toBe(401);
    expect((await call("GET", "/v1/schema", { token: fresh.token })).status).toBe(200);
  });

  it("no body, an empty object or immediate: false keep the 24 h grace window", async () => {
    const owner = await makeDevice("owner", T0);
    setClock(DEV, T0);
    for (const body of [undefined, {}, { immediate: false }]) {
      const target = await makeDevice("device", T0);
      const res = await call("POST", `/v1/devices/${target.id}/rotate`, { token: owner.token, body });
      expect(res.status, JSON.stringify(body)).toBe(200);
      expect((await call("GET", "/v1/schema", { token: target.token })).status, JSON.stringify(body)).toBe(200);
    }
  });

  it("a body that is not a JSON object is rejected and the old token stays untouched", async () => {
    const owner = await makeDevice("owner", T0);
    const target = await makeDevice("device", T0);
    setClock(DEV, T0);
    for (const body of ["oops", [1, 2], 7]) {
      const res = await call("POST", `/v1/devices/${target.id}/rotate`, { token: owner.token, body });
      expect(res.status, JSON.stringify(body)).toBe(422);
    }
    expect((await call("GET", "/v1/schema", { token: target.token })).status).toBe(200);
  });

  it("a non-boolean immediate is rejected and changes nothing", async () => {
    const owner = await makeDevice("owner", T0);
    const target = await makeDevice("device", T0);
    for (const immediate of ["true", 1, null]) {
      const res = await call("POST", `/v1/devices/${target.id}/rotate`, { token: owner.token, body: { immediate } });
      expect(res.status, String(immediate)).toBe(422);
    }
    expect((await call("GET", "/v1/schema", { token: target.token })).status).toBe(200);
  });
});

describe("debug switches stay out of the deployed config", () => {
  it("wrangler.example.toml sets neither ENABLE_PROBE nor DEV_CLOCK in any [vars] table", () => {
    const text: string = wranglerText;
    let inVars = false;
    for (const raw of text.split(/\r?\n/)) {
      const line = raw.trim();
      if (line.startsWith("#") || line === "") continue;
      if (line.startsWith("[")) inVars = /^\[(env\.[\w-]+\.)?vars\]$/.test(line);
      if (line.startsWith("vars") || inVars) {
        expect(line, `vars line: ${line}`).not.toMatch(/ENABLE_PROBE|DEV_CLOCK/);
      }
    }
    expect(text).not.toMatch(/^\s*[^#\s].*(ENABLE_PROBE|DEV_CLOCK)/m);
  });

  it("the test environment has neither switch set, so the probe route is 404", async () => {
    expect(testEnv.ENABLE_PROBE).toBeUndefined();
    const res = await call("POST", "/v1/_probe/batches", { body: { n: 1 } });
    expect(res.status).toBe(404);
  });
});

describe("authentication on every route", () => {
  it("every route except GET /v1/health answers 401 without a token", async () => {
    const open = ROUTES.filter((r) => r.scopes === "public");
    expect(open.map((r) => `${r.method} ${r.path}`)).toEqual(["GET /v1/health"]);
    for (const r of ROUTES) {
      if (r.scopes === "public") continue;
      const res = await call(r.method, r.path.replace(/:[a-z]+/g, "x"));
      expect(res.status, `${r.method} ${r.path}`).toBe(401);
    }
  });

  it("every route answers 401 for an unknown token", async () => {
    for (const r of ROUTES) {
      if (r.scopes === "public") continue;
      const res = await call(r.method, r.path.replace(/:[a-z]+/g, "x"), { token: "not-a-real-token" });
      expect(res.status, `${r.method} ${r.path}`).toBe(401);
    }
  });

  it("public GET /v1/health returns only ok, schema_version and mode", async () => {
    const res = await call("GET", "/v1/health");
    expect(res.status).toBe(200);
    expect(Object.keys((await res.json()) as object).sort()).toEqual(["mode", "ok", "schema_version"]);
  });
});
