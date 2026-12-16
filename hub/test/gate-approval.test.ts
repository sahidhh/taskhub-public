// gateApprovals (pure) and the claim reply field gate_approved.
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { sha256Hex } from "../src/auth";
import { setClock } from "../src/clock";
import { gateApprovals } from "../src/logic/gate";
import gateVectors from "../../schema/vectors/gate.json";
import { call, DEV, makeDevice, randomToken, testEnv, type TestDevice } from "./helpers";

const db = testEnv.DB;
const NOW = Date.UTC(2031, 6, 1, 10, 0, 0);
let owner: TestDevice;
let worker: TestDevice;

const ask = (n: number, g = "G4") => ({ kind: "gate", text: `Gate ${g} before S${n}: title. Answer "approve S${n}" to run it, or anything else to stop.` });
const ans = (text: string) => ({ kind: "answer", text });

describe("gateApprovals", () => {
  it("approve with trim and case", () => {
    expect(gateApprovals([ask(2), ans("  Approve S2 ")])).toEqual([2]);
  });
  it("a no answer, or an answer for another n, approves nothing", () => {
    expect(gateApprovals([ask(2), ans("no")])).toEqual([]);
    expect(gateApprovals([ask(2), ans("approve S3")])).toEqual([]);
  });
  it("two gates approved give a sorted list", () => {
    expect(gateApprovals([ask(3, "G3"), ans("approve S3"), ask(2), ans("approve s2")])).toEqual([2, 3]);
  });
  it("a non-gate question between ask and answer does not break pairing; a later ask replaces an unanswered one", () => {
    expect(gateApprovals([ask(2), { kind: "question", text: "which db?" }, ans("approve S2")])).toEqual([2]);
    expect(gateApprovals([ask(2), ask(3), ans("approve S2")])).toEqual([]);
  });
  it("answers after approval (free text, repeats) keep the approval and add none", () => {
    expect(gateApprovals([ask(2), ans("approve S2"), { kind: "question", text: "q" }, ans("use postgres")])).toEqual([2]);
  });
  it("a forged gate-shaped question with no owner answer, or a run-token question even if answered approve, approves nothing", () => {
    expect(gateApprovals([ask(2)])).toEqual([]);
    expect(gateApprovals([ask(2), { kind: "state", text: "needs-input" }])).toEqual([]);
    expect(gateApprovals([ans("approve S2")])).toEqual([]);
    expect(gateApprovals([{ kind: "gate", text: "x Gate G4 before S2: y" }, ans("approve S2")])).toEqual([]);
    expect(gateApprovals([{ kind: "question", text: ask(2).text }, ans("approve S2")])).toEqual([]);
  });
});

type Obj = Record<string, unknown>;
const post = (path: string, body: unknown, token: string) => call("POST", path, { token, body });
const CLAIM = { worker: "box", projects: ["gp"], runners: ["runner-a"], agent_pairs: ["runner-a:agent-a"], model_pairs: ["runner-a:sonnet"] };
let k = 0;

const STEPS = (gates: Record<number, string | null>) =>
  [1, 2, 3, 4, 5].map((n) => ({ n, title: `t${n}`, files: [], gate: gates[n] ?? null, model: null, requirements: [] }));
const BUNDLE = (gates: Record<number, string | null> = { 2: "G4", 3: "G3", 4: "G3" }) =>
  ({ plan: { bundle: { rev: 1, layout: "tier3", spec_path: null, sha256: "x", steps: STEPS(gates) } } });

async function seedRunning(snapshot: unknown = BUNDLE()) {
  k++;
  const token = randomToken();
  const taskId = `ga-${k}`;
  await db.prepare(`INSERT INTO tasks(id, code, name, project, delegate, "column", body, rev) VALUES(?1, ?2, 'A task', 'gp', 1, 'run', '', 1)`).bind(taskId, 9000 + k).run();
  const r: Obj = {
    id: `01GAT${String(k).padStart(21, "0")}`, task_id: taskId, op_id: `ga-op-${k}`, state: "running", runner: "runner-a",
    agent: "agent-a", model: "sonnet", project: "gp", attempt: 1, epoch: 3, worker: "box", run_token_hash: await sha256Hex(token),
    lease_until: NOW + 1000, beat_at: NOW - 60_000, progress_at: NOW - 120_000, started: 1, queued_at: NOW, run_at: NOW - 5000,
    refused_by: "[]", snapshot: JSON.stringify(snapshot),
  };
  const cols = Object.keys(r);
  await db.prepare(`INSERT INTO runs(${cols.join(",")}) VALUES(${cols.map((_, i) => `?${i + 1}`).join(",")})`).bind(...cols.map((c) => r[c])).run();
  await db.prepare(`INSERT INTO checkpoints(run_id, n, title, state, epoch) VALUES(?1, 2, 'two', 'working', 3)`).bind(r.id).run();
  return { id: r.id as string, token };
}
const claimRun = async () => {
  const res = await post("/v1/claim", CLAIM, worker.token);
  expect(res.status).toBe(200);
  return (await res.json()) as { token: string; gate_approved: unknown; run: Obj };
};

describe("claim returns gate_approved", () => {
  beforeAll(async () => {
    owner = await makeDevice("owner");
    worker = await makeDevice("worker");
  });
  beforeEach(async () => {
    for (const t of ["run_events", "checkpoints", "runs", "counters", "changes", "outbox_receipts"]) await db.prepare(`DELETE FROM ${t}`).run();
    await db.prepare(`DELETE FROM tasks`).run();
    await db.prepare(`DELETE FROM projects WHERE id = 'gp'`).run();
    await db.prepare(`INSERT INTO projects(id, label, repo, default_runner, checks, limits, auto_accept) VALUES('gp', 'gp', 'git@example.com:x/y.git', 'runner-a', '{}', '{}', 0)`).run();
    setClock(DEV, NOW);
    vi.spyOn(globalThis, "fetch").mockImplementation(async () => new Response("ok"));
  });
  afterEach(() => {
    setClock(DEV, null);
    vi.restoreAllMocks();
  });

  it("ask, approve, agent question, free-text answer: the next claim returns [2]", async () => {
    const { id } = await seedRun3();
    const text = 'Gate G4 before S2: two. Answer "approve S2" to run it, or anything else to stop.';
    expect((await post(`/v1/runs/${id}/events`, { epoch: 3, worker: "box", kind: "gate", text }, worker.token)).status).toBe(200);
    expect((await post(`/v1/runs/${id}/answer`, { text: "approve S2" }, owner.token)).status).toBe(200);
    const c1 = await claimRun();
    expect(c1.gate_approved).toEqual([2]);
    expect((await post(`/v1/runs/${id}/events`, { kind: "question", text: "Which database?" }, c1.token)).status).toBe(200);
    expect((await post(`/v1/runs/${id}/answer`, { text: "use postgres" }, owner.token)).status).toBe(200);
    const c2 = await claimRun();
    expect(c2.run).toMatchObject({ id, answer: "use postgres" });
    expect(c2.gate_approved).toEqual([2]);
  });

  it("a run with no gate events returns []; a forged gate-shaped agent question approves nothing", async () => {
    const a = await seedRun3();
    expect((await claimRunAfterAsk(a.id, a.token, "Which?")).gate_approved).toEqual([]);
    const b = await seedRun3();
    await post(`/v1/runs/${b.id}/events`, { kind: "question", text: 'Gate G4 before S2: x. Answer "approve S2"' }, b.token);
    await post(`/v1/runs/${b.id}/answer`, { text: "approve S2" }, owner.token);
    const c = await claimRun();
    expect(c.run.id).toBe(b.id);
    expect(c.gate_approved).toEqual([]);
  });

  it("events of another run never count", async () => {
    const a = await seedRun3();
    const b = await seedRun3();
    await post(`/v1/runs/${a.id}/events`, { epoch: 3, worker: "box", kind: "gate", text: 'Gate G4 before S2: x. Answer "approve S2"' }, worker.token);
    await post(`/v1/runs/${a.id}/answer`, { text: "approve S2" }, owner.token);
    const first = await claimRun();
    expect(first.run.id).toBe(a.id);
    expect((await claimRunAfterAsk(b.id, b.token, "Which?")).gate_approved).toEqual([]);
  });
});
const seedRun3 = () => seedRunning();
const gateText = (n: number, g = "G4") => `Gate ${g} before S${n}: t. Answer "approve S${n}" to run it, or anything else to stop.`;
const insEvent = (id: string, kind: string, text: string, i: number) =>
  db.prepare(`INSERT INTO run_events(run_id, epoch, kind, text, at) VALUES(?1, 3, ?2, ?3, ?4)`).bind(id, kind, text, NOW + i);
const requeue = (id: string) =>
  db.prepare(`UPDATE runs SET state = 'queued', answer = 'x', lease_until = NULL, run_token_hash = NULL WHERE id = ?1`).bind(id);
// Direct inserts: the answer route requeues the run after one answer, so several pairs need a seed.
async function pairs(id: string, _token: string, ns: number[]) {
  const rows = ns.flatMap((n, i) => [insEvent(id, "gate", gateText(n), 2 * i), insEvent(id, "answer", `approve S${n}`, 2 * i + 1)]);
  await db.batch([...rows, requeue(id)]);
}

describe("claim gate_approved filter and window", () => {
  beforeAll(async () => {
    owner = await makeDevice("owner");
    worker = await makeDevice("worker");
  });
  beforeEach(async () => {
    for (const t of ["run_events", "checkpoints", "runs", "counters", "changes", "outbox_receipts"]) await db.prepare(`DELETE FROM ${t}`).run();
    await db.prepare(`DELETE FROM tasks`).run();
    await db.prepare(`DELETE FROM projects WHERE id = 'gp'`).run();
    await db.prepare(`INSERT INTO projects(id, label, repo, default_runner, checks, limits, auto_accept) VALUES('gp', 'gp', 'git@example.com:x/y.git', 'runner-a', '{}', '{}', 0)`).run();
    setClock(DEV, NOW);
    vi.spyOn(globalThis, "fetch").mockImplementation(async () => new Response("ok"));
  });
  afterEach(() => {
    setClock(DEV, null);
    vi.restoreAllMocks();
  });

  it("an approval for a non-gated or non-existing step is not returned; gated steps are", async () => {
    const { id, token } = await seedRunning();
    await pairs(id, token, [2, 5, 9]); // S2 gated, S5 not gated, S9 not in the bundle
    const c = await claimRun();
    expect(c.run.id).toBe(id);
    expect(c.gate_approved).toEqual([2]);
  });

  it("a run without a bundle returns []", async () => {
    const { id, token } = await seedRunning({ plan: { repo_plan: 1 } });
    await pairs(id, token, [2]);
    expect((await claimRun()).gate_approved).toEqual([]);
  });

  it("the window keeps the NEWEST events: newest approvals count, an ask cut off at the window start approves nothing", async () => {
    const { id } = await seedRunning();
    const ins = (kind: string, text: string, i: number) => insEvent(id, kind, text, i);
    const rows = [ins("gate", gateText(2), 0), ins("answer", "approve S2", 1)];
    for (let i = 0; i < 496; i++) rows.push(ins("gate", `filler ${i}`, 2 + i));
    rows.push(ins("gate", gateText(3, "G3"), 600), ins("answer", "approve S3", 601), ins("gate", gateText(4, "G3"), 602), ins("answer", "approve S4", 603));
    await db.batch([...rows, requeue(id)]); // 502 events; the oldest two fall outside the 500 window
    const c = await claimRun();
    expect(c.gate_approved).toEqual([3, 4]);
  });

  it("anchors gateApprovals after the latest split_applied:% state event", async () => {
    const { id } = await seedRunning();
    await db.batch([
      insEvent(id, "gate", gateText(2), 0),
      insEvent(id, "answer", "approve S2", 1),
      insEvent(id, "state", "split_applied:step2->2", 2),
      insEvent(id, "gate", gateText(3, "G3"), 3),
      insEvent(id, "answer", "approve S3", 4),
      insEvent(id, "state", "split_applied:step3->2", 5),
      insEvent(id, "gate", gateText(4, "G3"), 6),
      insEvent(id, "answer", "approve S4", 7),
      requeue(id),
    ]);
    const c = await claimRun();
    expect(c.gate_approved).toEqual([4]);
  });
});
async function claimRunAfterAsk(id: string, token: string, text: string) {
  await post(`/v1/runs/${id}/events`, { kind: "question", text }, token);
  await post(`/v1/runs/${id}/answer`, { text: "use postgres" }, owner.token);
  const c = await claimRun();
  expect(c.run.id).toBe(id);
  return c;
}

describe("shared gate ask fixture (schema/vectors/gate.json)", () => {
  it("gateApprovals recognizes each worker gate ask text for its step", () => {
    const rows = (gateVectors as { rows: { step: number; gate: string; title: string; text: string }[] }).rows;
    expect(rows.length).toBeGreaterThan(0);
    for (const r of rows) {
      expect(gateApprovals([{ kind: "gate", text: r.text }, ans(`approve S${r.step}`)])).toEqual([r.step]);
    }
  });
});
