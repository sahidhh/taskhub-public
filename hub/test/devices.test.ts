import { afterEach, describe, expect, it } from "vitest";
import { sha256Hex } from "../src/auth";
import { setClock } from "../src/clock";
import { DEV, call, makeDevice, testEnv } from "./helpers";

afterEach(() => setClock(DEV, null));

type Dev = Record<string, unknown> & { id: string; scope: string };
const list = async (token: string) => ((await (await call("GET", "/v1/devices", { token })).json()) as { devices: Dev[] }).devices;

describe("pair and list", () => {
  it("pair returns a token once; list never shows a hash or the token", async () => {
    const owner = await makeDevice("owner");
    const res = await call("POST", "/v1/devices", { token: owner.token, body: { name: "phone", scope: "device" } });
    expect(res.status).toBe(201);
    const made = (await res.json()) as { id: string; token: string };
    expect(made.token).toMatch(/^[A-Za-z0-9_-]{43}$/);

    const row = await testEnv.DB.prepare(`SELECT token_hash, scope, name FROM devices WHERE id = ?1`)
      .bind(made.id)
      .first<{ token_hash: string; scope: string; name: string }>();
    expect(row?.token_hash).toBe(await sha256Hex(made.token));
    expect([row?.scope, row?.name]).toEqual(["device", "phone"]);

    const resList = await call("GET", "/v1/devices", { token: owner.token });
    const text = await resList.text();
    expect(text).not.toContain("token_hash");
    expect(text).not.toContain("prev_token_hash");
    expect(text).not.toContain(made.token);
    expect(text).not.toContain(row!.token_hash);
    const devices = (JSON.parse(text) as { devices: Dev[] }).devices;
    const phone = devices.find((d) => d.id === made.id)!;
    expect(Object.keys(phone).sort()).toEqual(
      ["client_version", "created", "id", "last_seen", "name", "projects", "revoked_at", "scope"].sort(),
    );

    // The new token works.
    expect((await call("GET", "/v1/schema", { token: made.token })).status).toBe(200);
  });

  it("every pairable scope is accepted; run and unknown scopes are rejected", async () => {
    const owner = await makeDevice("owner");
    for (const scope of [
      "owner", "device", "worker", "web",
      "service:export", "service:calendar", "service:enrich", "service:import", "service:freeze",
    ]) {
      const res = await call("POST", "/v1/devices", { token: owner.token, body: { name: scope, scope } });
      expect(res.status, scope).toBe(201);
    }
    for (const scope of ["run", "service:", "service:other", "root", 5, undefined]) {
      const res = await call("POST", "/v1/devices", { token: owner.token, body: { name: "x", scope } });
      expect(res.status, String(scope)).toBe(422);
      expect(((await res.json()) as { error: string }).error).toBe("rejected");
    }
  });

  it("bad bodies are rejected", async () => {
    const owner = await makeDevice("owner");
    for (const body of [{}, { name: "", scope: "device" }, { name: "x".repeat(101), scope: "device" }, { name: 3, scope: "device" }, [1], "s"]) {
      const res = await call("POST", "/v1/devices", { token: owner.token, body });
      expect(res.status, JSON.stringify(body)).toBe(422);
    }
    const bad = await call("POST", "/v1/devices", { token: owner.token, headers: { "content-type": "application/json" } });
    expect(bad.status).toBe(422);
  });

  it("device scope can read the list (read-only)", async () => {
    const dev = await makeDevice("device");
    const devices = await list(dev.token);
    expect(devices.some((d) => d.id === dev.id)).toBe(true);
  });
});

describe("rotate", () => {
  it("old token works under 24 h and gets 401 after; new token works", async () => {
    const t0 = 2_000_000_000_000;
    const owner = await makeDevice("owner", t0);
    const target = await makeDevice("device", t0);

    setClock(DEV, t0);
    const res = await call("POST", `/v1/devices/${target.id}/rotate`, { token: owner.token });
    expect(res.status).toBe(200);
    const fresh = (await res.json()) as { id: string; token: string };
    expect(fresh.id).toBe(target.id);
    expect(fresh.token).not.toBe(target.token);

    const row = await testEnv.DB.prepare(`SELECT prev_token_hash, prev_valid_until, token_hash FROM devices WHERE id = ?1`)
      .bind(target.id)
      .first<{ prev_token_hash: string; prev_valid_until: number; token_hash: string }>();
    expect(row?.prev_token_hash).toBe(target.hash);
    expect(row?.prev_valid_until).toBe(t0 + 24 * 3_600_000);
    expect(row?.token_hash).toBe(await sha256Hex(fresh.token));

    setClock(DEV, t0 + 24 * 3_600_000 - 1);
    expect((await call("GET", "/v1/schema", { token: target.token })).status).toBe(200);
    expect((await call("GET", "/v1/schema", { token: fresh.token })).status).toBe(200);

    setClock(DEV, t0 + 24 * 3_600_000 + 1);
    expect((await call("GET", "/v1/schema", { token: target.token })).status).toBe(401);
    expect((await call("GET", "/v1/schema", { token: fresh.token })).status).toBe(200);
  });

  it("rotating an unknown or revoked device is 404", async () => {
    const owner = await makeDevice("owner");
    const gone = await makeDevice("device");
    await call("DELETE", `/v1/devices/${gone.id}`, { token: owner.token });
    for (const id of ["nope", gone.id]) {
      const res = await call("POST", `/v1/devices/${id}/rotate`, { token: owner.token });
      expect(res.status, id).toBe(404);
    }
  });
});

describe("revoke", () => {
  it("owner revoke: the next request with that token is 401; list shows revoked_at", async () => {
    const owner = await makeDevice("owner");
    const phone = await makeDevice("device");
    expect((await call("GET", "/v1/schema", { token: phone.token })).status).toBe(200);

    const res = await call("DELETE", `/v1/devices/${phone.id}`, { token: owner.token });
    expect(res.status).toBe(200);
    expect((await call("GET", "/v1/schema", { token: phone.token })).status).toBe(401);

    const row = (await list(owner.token)).find((d) => d.id === phone.id)!;
    expect(typeof row.revoked_at).toBe("number");

    // Revoking again is fine and keeps the first time.
    const again = await call("DELETE", `/v1/devices/${phone.id}`, { token: owner.token });
    expect(again.status).toBe(200);
    expect((await list(owner.token)).find((d) => d.id === phone.id)!.revoked_at).toBe(row.revoked_at);
  });

  it("revoke of an unknown id is 404", async () => {
    const owner = await makeDevice("owner");
    expect((await call("DELETE", "/v1/devices/nope", { token: owner.token })).status).toBe(404);
  });

  it("DELETE /devices/self revokes the calling device only", async () => {
    const phone = await makeDevice("device");
    const other = await makeDevice("device");
    const res = await call("DELETE", "/v1/devices/self", { token: phone.token });
    expect(res.status).toBe(200);
    expect(((await res.json()) as { id: string }).id).toBe(phone.id);
    expect((await call("GET", "/v1/schema", { token: phone.token })).status).toBe(401);
    expect((await call("GET", "/v1/schema", { token: other.token })).status).toBe(200);
  });
});

describe("negative scopes", () => {
  it("device scope cannot pair or revoke another device", async () => {
    const dev = await makeDevice("device");
    const other = await makeDevice("device");
    const pair = await call("POST", "/v1/devices", { token: dev.token, body: { name: "x", scope: "device" } });
    expect(pair.status).toBe(403);
    const rev = await call("DELETE", `/v1/devices/${other.id}`, { token: dev.token });
    expect(rev.status).toBe(403);
    const rot = await call("POST", `/v1/devices/${other.id}/rotate`, { token: dev.token });
    expect(rot.status).toBe(403);
    expect((await call("GET", "/v1/schema", { token: other.token })).status).toBe(200);
  });

  it("worker scope cannot list devices; owner cannot use /devices/self", async () => {
    const worker = await makeDevice("worker");
    const res = await call("GET", "/v1/devices", { token: worker.token });
    expect(res.status).toBe(403);
    expect(((await res.json()) as { error: string }).error).toBe("forbidden");
    const owner = await makeDevice("owner");
    expect((await call("DELETE", "/v1/devices/self", { token: owner.token })).status).toBe(403);
  });

  it("GET /v1/devices parses valid projects JSON and falls back to null on malformed JSON", async () => {
    const owner = await makeDevice("owner");
    const w1 = await makeDevice("worker");
    const w2 = await makeDevice("worker");
    await testEnv.DB.prepare(`UPDATE devices SET projects = ?1 WHERE id = ?2`).bind('["taskhub","demo-scraper"]', w1.id).run();
    await testEnv.DB.prepare(`UPDATE devices SET projects = ?1 WHERE id = ?2`).bind("{bad-json", w2.id).run();
    const devices = await list(owner.token);
    expect(devices.find((d) => d.id === w1.id)?.projects).toEqual(["taskhub", "demo-scraper"]);
    expect(devices.find((d) => d.id === w2.id)?.projects).toBeNull();
  });
});
