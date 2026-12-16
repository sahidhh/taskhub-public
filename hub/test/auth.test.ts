import { afterEach, describe, expect, it, vi } from "vitest";
import { authStats, sha256Hex } from "../src/auth";
import { nowMs, setClock } from "../src/clock";
import { ENUMS, LIMITS, SCHEMA_VERSION } from "../src/generated/schema";
import { checkSchema } from "../src/routes/meta";
import { ROUTES, scopeAllowed } from "../src/scopes";
import { DEV, call, makeDevice, revokeDevice, rotateDevice, testEnv } from "./helpers";

afterEach(() => {
  setClock(DEV, null);
  vi.restoreAllMocks();
});

type Err = { error: string; message: string };

describe("401 unauthorized", () => {
  it("missing token", async () => {
    const res = await call("GET", "/v1/tasks");
    expect(res.status).toBe(401);
    const body = (await res.json()) as Err;
    expect(body.error).toBe("unauthorized");
    expect(typeof body.message).toBe("string");
  });

  it("unknown token", async () => {
    const res = await call("GET", "/v1/tasks", { token: "not-a-real-token" });
    expect(res.status).toBe(401);
    expect(((await res.json()) as Err).error).toBe("unauthorized");
  });

  it("malformed Authorization header", async () => {
    const res = await call("GET", "/v1/tasks", { headers: { authorization: "Basic abc" } });
    expect(res.status).toBe(401);
  });

  it("revoked token", async () => {
    const d = await makeDevice("owner");
    expect((await call("GET", "/v1/schema", { token: d.token })).status).toBe(200);
    await revokeDevice(d);
    const res = await call("GET", "/v1/schema", { token: d.token });
    expect(res.status).toBe(401);
    expect(((await res.json()) as Err).error).toBe("unauthorized");
  });

  it("failed attempts are counted per isolate", async () => {
    const before = authStats.unauthorized;
    await call("GET", "/v1/tasks");
    await call("GET", "/v1/tasks", { token: "nope" });
    expect(authStats.unauthorized).toBe(before + 2);
  });
});

describe("rotation window", () => {
  it("old token works before prev_valid_until and gets 401 after", async () => {
    const t0 = 1_800_000_000_000;
    const old = await makeDevice("device", t0);
    const until = t0 + 24 * 3_600_000;
    const fresh = await rotateDevice(old, until);

    setClock(DEV, t0 + 3_600_000);
    expect((await call("GET", "/v1/schema", { token: old.token })).status).toBe(200);
    expect((await call("GET", "/v1/schema", { token: fresh.token })).status).toBe(200);

    setClock(DEV, until + 1);
    const res = await call("GET", "/v1/schema", { token: old.token });
    expect(res.status).toBe(401);
    expect((await call("GET", "/v1/schema", { token: fresh.token })).status).toBe(200);
  });

  it("the clock setter is a no-op without DEV_CLOCK", () => {
    const before = nowMs();
    expect(setClock({}, 5)).toBe(false);
    expect(setClock({ DEV_CLOCK: "0" }, 5)).toBe(false);
    expect(Math.abs(nowMs() - before)).toBeLessThan(5000);
    expect(setClock(DEV, 5)).toBe(true);
    expect(nowMs()).toBe(5);
  });
});

describe("scope matrix", () => {
  // Transcribed from the (plus 3.1b freeze, and PATCH /:id for records).
  // Format: "METHOD path | scopes". "service" = any service:<name>.
  const SPEC6 = [
    "GET /v1/health | public",
    "GET /v1/schema | any",
    "GET /v1/tasks | owner,device,service,web",
    "GET /v1/tasks/:id | owner,device,web",
    "POST /v1/ops | owner,device,web,service:freeze",
    "PUT /v1/tasks/:id/body | owner,device,web",
    "POST /v1/tasks/:id/notes | owner,device,web,worker",
    "POST /v1/tasks/:id/column | owner,device,web",
    "DELETE /v1/tasks/:id | owner",
    "POST /v1/tasks/:id/restore | owner,device,web",
    "GET /v1/changes | owner,device,service,web",
    "GET /v1/tasks/:id/docs/:kind | owner,device,web",
    "PUT /v1/tasks/:id/docs/:kind | owner,device,web",
    "PUT /v1/tasks/:id/plan-bundle | owner",
    "GET /v1/tasks/:id/plan-bundle | owner,device,web",
    "DELETE /v1/tasks/:id/plan-bundle | owner",
    "GET /v1/inbox | owner,device,web",
    "POST /v1/suggestions/:id/accept | owner,device,web",
    "POST /v1/suggestions/:id/reject | owner,device,web",
    "POST /v1/suggestions | service:enrich",
    "GET /v1/sections | any-but-run",
    "GET /v1/projects | any-but-run",
    "GET /v1/columns | any-but-run",
    "POST /v1/sections | owner",
    "PATCH /v1/sections/:id | owner",
    "POST /v1/projects | owner",
    "PATCH /v1/projects/:id | owner",
    "POST /v1/columns | owner",
    "PATCH /v1/columns/:id | owner",
    "POST /v1/tasks/:id/runs | owner,device,web",
    "POST /v1/tasks/:id/plan-gen | owner,device,web",
    "GET /v1/runs | owner,device,web",
    "GET /v1/runs/:id | owner,device,web",
    "POST /v1/runs/:id/cancel | owner,device,web",
    "POST /v1/runs/:id/accept | owner,device,web",
    "POST /v1/runs/:id/reject | owner,device,web",
    "POST /v1/runs/:id/answer | owner,device,web",
    "POST /v1/claim | worker",
    "POST /v1/runs/:id/beat | worker",
    "POST /v1/runs/:id/release | worker",
    "POST /v1/runs/:id/retry | owner,device,web",
    "POST /v1/runs/:id/plan | worker",
    "POST /v1/runs/:id/checkpoint | worker",
    "POST /v1/runs/:id/events | worker,run",
    "POST /v1/runs/:id/finish | worker",
    "POST /v1/runs/:id/base | worker",
    "GET /v1/runs/:id/bundle | worker",
    "POST /v1/runs/:id/merge | owner,device,web",
    "POST /v1/runs/:id/resume | owner,device,web",
    "POST /v1/runs/:id/split | owner,device,web",
    "POST /v1/runs/:id/merged | worker",
    "POST /v1/runs/:id/apply-split | worker",
    "POST /v1/runs/:id/apply-plan | worker",
    "GET /v1/errors | owner",
    "POST /v1/errors | service:freeze",
    "POST /v1/errors/ack | owner",
    "GET /v1/devices | owner,device",
    "POST /v1/devices | owner",
    "POST /v1/devices/:id/rotate | owner",
    "DELETE /v1/devices/:id | owner",
    "DELETE /v1/devices/self | device",
    "GET /v1/export | service:export",
    "POST /v1/import | service:import",
  ];

  it("scopes.ts rows equal the route table transcription, in order", () => {
    const rows = ROUTES.map(
      (r) => `${r.method} ${r.path} | ${typeof r.scopes === "string" ? r.scopes : r.scopes.join(",")}`,
    );
    expect(rows).toEqual(SPEC6);
  });

  const SCOPES = ["owner", "device", "web", "worker", "run", "service:other"];

  it("every protected route: one disallowed scope gets 403 forbidden; an allowed scope gets past the gate", async () => {
    const dev: Record<string, string> = {};
    for (const s of [...SCOPES, "service:freeze", "service:export", "service:import", "service:enrich"]) {
      dev[s] = (await makeDevice(s)).token;
    }
    for (const r of ROUTES) {
      const path = r.path.replace(/:[a-z]+/g, "x");
      if (r.scopes === "public" || r.scopes === "any") continue;

      const bad = SCOPES.find((s) => !scopeAllowed(r.scopes, s));
      expect(bad, `${r.method} ${r.path} has a disallowed scope`).toBeDefined();
      const res = await call(r.method, path, { token: dev[bad!] });
      expect(res.status, `${r.method} ${r.path} as ${bad}`).toBe(403);
      expect(((await res.json()) as Err).error).toBe("forbidden");

      const good = Object.keys(dev).find((s) => scopeAllowed(r.scopes, s));
      expect(good, `${r.method} ${r.path} has an allowed scope`).toBeDefined();
      const ok = await call(r.method, path, { token: dev[good!] });
      // Past the auth gate: not 401, and not 403 `forbidden`. A 403 `read_only` (mode gate) is past it too.
      expect(ok.status, `${r.method} ${r.path} as ${good}`).not.toBe(401);
      if (ok.status === 403) expect(((await ok.json()) as Err).error).toBe("read_only");
    }
  });

  it("service rules: 'service' means any service; a named service means only that one", () => {
    expect(scopeAllowed(["owner", "service"], "service:calendar")).toBe(true);
    expect(scopeAllowed(["service:export"], "service:export")).toBe(true);
    expect(scopeAllowed(["service:export"], "service:import")).toBe(false);
    expect(scopeAllowed(["owner", "service"], "service:")).toBe(false);
    expect(scopeAllowed("any", "bogus")).toBe(false);
    expect(scopeAllowed("any-but-run", "run")).toBe(false);
  });

  it("an unknown stored scope is forbidden everywhere", async () => {
    const d = await makeDevice("godmode");
    const res = await call("GET", "/v1/schema", { token: d.token });
    expect(res.status).toBe(403);
  });

  it("DELETE /v1/devices/self is matched before /v1/devices/:id", async () => {
    const owner = await makeDevice("owner");
    const dev = await makeDevice("device");
    const gone = await makeDevice("device"); // the real handler revokes the caller, so use a spare
    expect((await call("DELETE", "/v1/devices/self", { token: owner.token })).status).toBe(403);
    expect((await call("DELETE", "/v1/devices/self", { token: gone.token })).status).not.toBe(403);
    expect((await call("DELETE", "/v1/devices/abc", { token: dev.token })).status).toBe(403);
  });

  it("an unknown path is 404 not_found", async () => {
    const owner = await makeDevice("owner");
    const res = await call("GET", "/v1/nope", { token: owner.token });
    expect(res.status).toBe(404);
    expect(((await res.json()) as Err).error).toBe("not_found");
  });
});

describe("/health and /schema", () => {
  it("GET /health works without a token", async () => {
    await testEnv.DB.prepare(`UPDATE meta SET value = 'shadow' WHERE "key" = 'mode'`).run();
    const res = await call("GET", "/v1/health");
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ ok: true, schema_version: 1, mode: "shadow" });
  });

  it("GET /health reads mode from meta", async () => {
    await testEnv.DB.prepare(`UPDATE meta SET value = 'live' WHERE "key" = 'mode'`).run();
    try {
      const body = (await (await call("GET", "/v1/health")).json()) as { mode: string };
      expect(body.mode).toBe("live");
    } finally {
      await testEnv.DB.prepare(`UPDATE meta SET value = 'live' WHERE "key" = 'mode'`).run();
    }
  });

  it("GET /schema needs a token and returns the generated enums and limits", async () => {
    expect((await call("GET", "/v1/schema")).status).toBe(401);
    for (const scope of ["owner", "device", "worker", "run", "service:x"]) {
      const d = await makeDevice(scope);
      const res = await call("GET", "/v1/schema", { token: d.token });
      expect(res.status, scope).toBe(200);
      const body = (await res.json()) as {
        schema_version: number;
        enums: unknown;
        limits: unknown;
      };
      expect(body.schema_version).toBe(SCHEMA_VERSION);
      expect(body.enums).toEqual(ENUMS);
      expect(body.limits).toEqual(LIMITS);
    }
  });
});

describe("checkSchema", () => {
  it("returns 426 upgrade_required for major 2", async () => {
    const res = checkSchema(2);
    expect(res?.status).toBe(426);
    expect(((await res!.json()) as Err).error).toBe("upgrade_required");
  });

  it("returns null for the known major and for non-integers", () => {
    expect(checkSchema(1)).toBeNull();
    expect(checkSchema(0)).toBeNull();
    expect(checkSchema("2")).toBeNull();
    expect(checkSchema(1.5)).toBeNull();
    expect(checkSchema(undefined)).toBeNull();
  });
});

describe("no token or hash leaves the hub", () => {
  it("no console call in src/ names a token, hash or authorization value", () => {
    const glob = (
      import.meta as unknown as {
        glob: (p: string, o: object) => Record<string, string>;
      }
    ).glob("../src/**/*.ts", { query: "?raw", import: "default", eager: true });
    const files = Object.entries(glob);
    expect(files.length).toBeGreaterThan(5);
    for (const [file, src] of files) {
      const calls = src.match(/console\.\w+\([^;]*\)/g) ?? [];
      for (const c of calls) {
        expect(c, file).not.toMatch(/token|hash|authorization|bearer|secret/i);
      }
    }
  });

  it("a request logs nothing with the token or hash, and no response carries them", async () => {
    const logs: string[] = [];
    for (const m of ["log", "info", "warn", "error", "debug"] as const) {
      vi.spyOn(console, m).mockImplementation((...a: unknown[]) => {
        logs.push(a.map(String).join(" "));
      });
    }
    const d = await makeDevice("owner");
    const hash = await sha256Hex(d.token);
    const bodies: string[] = [];
    for (const [method, path, token] of [
      ["GET", "/v1/schema", d.token],
      ["GET", "/v1/schema", "wrong-" + d.token],
      ["GET", "/v1/tasks", undefined],
      ["GET", "/v1/health", d.token],
      ["POST", "/v1/claim", d.token],
    ] as const) {
      const res = await call(method, path, { token });
      bodies.push(await res.text(), JSON.stringify([...res.headers]));
    }
    for (const text of [...logs, ...bodies]) {
      expect(text).not.toContain(d.token);
      expect(text).not.toContain(hash);
    }
  });

  it("a token is stored only as its hash", async () => {
    const d = await makeDevice("device");
    const row = await testEnv.DB.prepare(`SELECT token_hash FROM devices WHERE id = ?1`)
      .bind(d.id)
      .first<{ token_hash: string }>();
    expect(row?.token_hash).toBe(await sha256Hex(d.token));
    expect(row?.token_hash).not.toBe(d.token);
    expect(row?.token_hash).toMatch(/^[0-9a-f]{64}$/);
  });
});

describe("last_seen and client_version", () => {
  it("writes last_seen once an hour and stores X-Client when it changes", async () => {
    const t0 = 1_900_000_000_000;
    const d = await makeDevice("device", t0);
    const read = () =>
      testEnv.DB.prepare(`SELECT last_seen, client_version FROM devices WHERE id = ?1`)
        .bind(d.id)
        .first<{ last_seen: number | null; client_version: string | null }>();

    setClock(DEV, t0);
    await call("GET", "/v1/schema", { token: d.token, headers: { "x-client": "ntkanban/1.0" } });
    expect(await read()).toEqual({ last_seen: t0, client_version: "ntkanban/1.0" });

    setClock(DEV, t0 + 60_000);
    await call("GET", "/v1/schema", { token: d.token, headers: { "x-client": "ntkanban/1.0" } });
    expect((await read())?.last_seen).toBe(t0); // within the hour: no write

    setClock(DEV, t0 + 120_000);
    await call("GET", "/v1/schema", { token: d.token, headers: { "x-client": "ntkanban/1.1" } });
    expect(await read()).toEqual({ last_seen: t0 + 120_000, client_version: "ntkanban/1.1" });

    setClock(DEV, t0 + 3_600_000 + 120_001);
    await call("GET", "/v1/schema", { token: d.token });
    expect((await read())?.last_seen).toBe(t0 + 3_600_000 + 120_001);
  });
});
