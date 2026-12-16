// errors feed, ntfy sender with sent-markers, budget guard, unauthorized alert. fetch is mocked.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetBudgetForTests } from "../src/budget";
import { setClock } from "../src/clock";
import { logError } from "../src/errlog";
import { handle } from "../src/index";
import { notify } from "../src/ntfy";
import { call, DEV, makeDevice, randomToken, testEnv } from "./helpers";

// A ctx that keeps the background promises, so a test can wait for the minute flush.
const waits: Promise<unknown>[] = [];
const ctx = {
  waitUntil(p: Promise<unknown>) {
    waits.push(p);
  },
  passThroughOnException() {},
} as unknown as ExecutionContext;
const settle = async () => {
  await Promise.all(waits.splice(0));
};

function req(path: string, token?: string, headers: Record<string, string> = {}): Promise<Response> {
  const h = { ...headers };
  if (token) h.authorization = `Bearer ${token}`;
  return handle(new Request(`http://hub.test${path}`, { headers: h }), testEnv, ctx);
}

const day = (y: number, m: number, d: number, hour = 0, min = 0) => Date.UTC(y, m - 1, d, hour, min);
const env = testEnv as unknown as Record<string, string | undefined>;
let tasksToken = "";
let opsToken = "";
let fetchMock: ReturnType<typeof vi.spyOn>;

async function seedRequests(on: string, n: number) {
  await testEnv.DB.prepare(`INSERT INTO counters(day, "key", n) VALUES(?1, 'requests', ?2)`).bind(on, n).run();
}
async function errorKinds(kind: string) {
  const { results } = await testEnv.DB.prepare(`SELECT message FROM errors WHERE kind = ?1`).bind(kind).all();
  return results;
}

beforeEach(() => {
  tasksToken = randomToken();
  opsToken = randomToken();
  env.NTFY_URL = "http://ntfy.test";
  env.NTFY_TOKEN_TASKS = tasksToken;
  env.NTFY_TOKEN_OPS = opsToken;
  fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async () => new Response("ok"));
  resetBudgetForTests();
});

afterEach(() => {
  vi.restoreAllMocks();
  setClock(DEV, null);
  delete env.NTFY_URL;
  delete env.NTFY_TOKEN_TASKS;
  delete env.NTFY_TOKEN_OPS;
  waits.length = 0;
});

describe("ntfy sender", () => {
  it("the same marker key twice sends one ntfy", async () => {
    setClock(DEV, day(2031, 1, 1, 9));
    expect(await notify(testEnv, "tasks", "Review ready", "#1", "m-one")).toBe(true);
    expect(await notify(testEnv, "tasks", "Review ready", "#1", "m-one")).toBe(false);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://ntfy.test/tasks");
    expect((init.headers as Record<string, string>).Authorization).toBe(`Bearer ${tasksToken}`);
    expect(init.signal).toBeInstanceOf(AbortSignal);
    await notify(testEnv, "taskhub-ops", "Other", "x", "m-two");
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const [url2, init2] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(url2).toBe("http://ntfy.test/taskhub-ops");
    expect((init2.headers as Record<string, string>).Authorization).toBe(`Bearer ${opsToken}`);
  });

  it("sends nothing and claims no marker when ntfy is not configured", async () => {
    setClock(DEV, day(2031, 1, 2, 9));
    delete env.NTFY_URL;
    expect(await notify(testEnv, "tasks", "t", "b", "m-unset")).toBe(false);
    expect(fetchMock).not.toHaveBeenCalled();
    env.NTFY_URL = "http://ntfy.test";
    expect(await notify(testEnv, "tasks", "t", "b", "m-unset")).toBe(true);
  });
});

describe("errlog", () => {
  it("a new error kind twice in one hour sends one ntfy; the next hour sends another", async () => {
    setClock(DEV, day(2031, 2, 1, 10, 5));
    await logError(testEnv, "hub", "kind_a", "first");
    await logError(testEnv, "hub", "kind_a", "second", { x: 1 });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    setClock(DEV, day(2031, 2, 1, 10, 55));
    await logError(testEnv, "hub", "kind_a", "third");
    expect(fetchMock).toHaveBeenCalledTimes(1);
    setClock(DEV, day(2031, 2, 1, 11, 5));
    await logError(testEnv, "hub", "kind_a", "fourth");
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(await errorKinds("kind_a")).toHaveLength(4);
    await logError(testEnv, "hub", "kind_b", "other kind");
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });
});

describe("budget guard", () => {
  it("at 60,000 requests one ops ntfy and X-Poll-Seconds 120 for workers and ntkanban only", async () => {
    setClock(DEV, day(2031, 3, 1, 8));
    await seedRequests("2031-03-01", 59_999);
    const worker = await makeDevice("worker");
    const phone = await makeDevice("device");
    const kanban = await makeDevice("device");
    const first = await req("/v1/sections", worker.token);
    expect(first.status).toBe(200);
    await settle();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect((fetchMock.mock.calls[0] as [string])[0]).toBe("http://ntfy.test/taskhub-ops");

    const w = await req("/v1/sections", worker.token);
    expect(w.status).toBe(200);
    expect(w.headers.get("X-Poll-Seconds")).toBe("120");
    const p = await req("/v1/sections", phone.token);
    expect(p.status).toBe(200);
    expect(p.headers.get("X-Poll-Seconds")).toBeNull();
    const k = await req("/v1/sections", kanban.token, { "x-client": "ntkanban/1.2" });
    expect(k.headers.get("X-Poll-Seconds")).toBe("120");

    // A later flush does not send a second ntfy.
    setClock(DEV, day(2031, 3, 1, 8, 5));
    await req("/v1/sections", phone.token);
    await settle();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("no header below the limit", async () => {
    setClock(DEV, day(2031, 3, 2, 8));
    const worker = await makeDevice("worker");
    await req("/v1/sections", worker.token);
    await settle();
    const w = await req("/v1/sections", worker.token);
    expect(w.headers.get("X-Poll-Seconds")).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("51 unauthorized requests in a day send one ops ntfy", async () => {
    setClock(DEV, day(2031, 4, 1, 8));
    for (let i = 0; i < 51; i++) {
      expect((await req("/v1/sections")).status).toBe(401);
    }
    await settle();
    expect(fetchMock).not.toHaveBeenCalled();
    setClock(DEV, day(2031, 4, 1, 8, 2));
    await req("/v1/health");
    await settle();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect((fetchMock.mock.calls[0] as [string])[0]).toBe("http://ntfy.test/taskhub-ops");
    setClock(DEV, day(2031, 4, 1, 8, 4));
    await req("/v1/health");
    await settle();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("50 unauthorized requests send nothing", async () => {
    setClock(DEV, day(2031, 4, 2, 8));
    for (let i = 0; i < 50; i++) await req("/v1/sections");
    setClock(DEV, day(2031, 4, 2, 8, 2));
    await req("/v1/health");
    await settle();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("an ntfy failure writes an errors row and the request still succeeds", async () => {
    setClock(DEV, day(2031, 5, 1, 8));
    await seedRequests("2031-05-01", 59_999);
    fetchMock.mockImplementation(async () => {
      throw new Error("network down");
    });
    const res = await req("/v1/health");
    expect(res.status).toBe(200);
    await settle();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const rows = await errorKinds("ntfy_failed");
    expect(rows).toHaveLength(1);
    expect(String((rows[0] as { message: string }).message)).toContain("network down");
  });

  it("an ntfy HTTP error also writes an errors row", async () => {
    setClock(DEV, day(2031, 5, 2, 8));
    fetchMock.mockImplementation(async () => new Response("no", { status: 500 }));
    expect(await notify(testEnv, "tasks", "t", "b", "m-500")).toBe(false);
    const rows = await errorKinds("ntfy_failed");
    expect(rows.some((r) => String((r as { message: string }).message).includes("500"))).toBe(true);
  });
});

describe("GET /errors", () => {
  it("owner reads the feed with since and limit; other scopes are refused", async () => {
    setClock(DEV, day(2031, 6, 1, 8));
    const owner = await makeDevice("owner");
    const phone = await makeDevice("device");
    await logError(testEnv, "hub", "feed_kind", "one", { a: 1 });
    await logError(testEnv, "hub", "feed_kind", "two");
    const all = await call("GET", "/v1/errors", { token: owner.token });
    expect(all.status).toBe(200);
    const body = (await all.json()) as { errors: { seq: number; kind: string; message: string; context: string | null }[]; next_since: number };
    const mine = body.errors.filter((e) => e.kind === "feed_kind");
    expect(mine.map((e) => e.message)).toEqual(["one", "two"]);
    expect(mine[0].context).toBe('{"a":1}');
    const after = await call("GET", `/v1/errors?since=${mine[0].seq}`, { token: owner.token });
    const b2 = (await after.json()) as { errors: { seq: number }[]; next_since: number };
    expect(b2.errors.every((e) => e.seq > mine[0].seq)).toBe(true);
    expect(b2.next_since).toBe(mine[1].seq);
    const one = await call("GET", "/v1/errors?limit=1", { token: owner.token });
    expect(((await one.json()) as { errors: unknown[] }).errors).toHaveLength(1);
    expect((await call("GET", "/v1/errors?limit=0", { token: owner.token })).status).toBe(422);
    expect((await call("GET", "/v1/errors?since=x", { token: owner.token })).status).toBe(422);
    expect((await call("GET", "/v1/errors", { token: phone.token })).status).toBe(403);
    expect((await call("GET", "/v1/errors")).status).toBe(401);
  });
});
