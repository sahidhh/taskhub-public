import { describe, expect, it } from "vitest";
import { parseBundle, type BundleFile } from "../src/logic/bundle";
import { parsePlan } from "../src/logic/plan";
import {
  PlanRebuildError,
  buildSplitCheckpoints,
  rebuildLegacyPlan,
  rebuildTier2,
  rebuildTier3,
  type CheckpointInput,
} from "../src/logic/plan-rebuild";
import { sha256 } from "../src/routes/plan-bundle";

const tier2Base = (extra: BundleFile[] = []): BundleFile[] => [
  { name: "spec.md", text: "# Spec\n\nSome spec.\n" },
  {
    name: "issues/01-setup.md",
    text: "---\nmodel: claude:sonnet\nrequirements: [REQ-1]\ngate: G3\n---\n# 01: Setup DB\n\nSetup schema.\n",
  },
  {
    name: "issues/02-api.md",
    text: "---\ndependencies: [01]\nmodel: claude:opus\nrequirements: [REQ-2, REQ-3]\ngate_level: 4\n---\n# 02: Build API\n\nBuild routes.\n",
  },
  {
    name: "issues/03-ui.md",
    text: "# 03: Build UI\n\n**Blocked by:** 01, 02\n\nBuild screens.\n",
  },
  ...extra,
];

const tier3Base = (extra: BundleFile[] = []): BundleFile[] => [
  {
    name: "PLAN.md",
    text: [
      "# Plan",
      "Spec: docs/spec.md",
      "",
      "- S1 - Setup DB (T001)",
      "- S2 - Build API (T002+T003) gate: G3",
      "- S3 - Build UI (T004)",
      "",
    ].join("\n"),
  },
  { name: "docs/spec.md", text: "# Spec\n" },
  { name: "tasks/T001-setup-db.md", text: "---\nid: T001\n---\n# T001: Setup DB\n" },
  { name: "tasks/T002-api-core.md", text: "---\nid: T002\nmodel: claude:opus\nrequirements: [REQ-2]\n---\n# T002: API Core\n" },
  { name: "tasks/T003-api-auth.md", text: "---\nid: T003\n---\n# T003: API Auth\n" },
  { name: "tasks/T004-build-ui.md", text: "---\nid: T004\n---\n# T004: Build UI\n" },
  ...extra,
];

describe("plan-rebuild: sha256 export", () => {
  it("computes deterministic sha256 regardless of file order", async () => {
    const a: BundleFile[] = [
      { name: "b.md", text: "hello" },
      { name: "a.md", text: "world" },
    ];
    const b: BundleFile[] = [a[1], a[0]];
    const h1 = await sha256(a);
    const h2 = await sha256(b);
    expect(h1).toMatch(/^[0-9a-f]{64}$/);
    expect(h1).toBe(h2);
  });
});

describe("plan-rebuild: tier2", () => {
  it("merge_continue filters completed steps, renumbers 01..M, remaps dependencies and Blocked by, and keeps spec.md", () => {
    const cps: CheckpointInput[] = [
      { n: 1, title: "Setup DB", state: "completed", commit: "abc123", epoch: 1, at: 100 },
      { n: 2, title: "Build API", state: "failed", commit: null, epoch: 1, at: 101 },
      { n: 3, title: "Build UI", state: "pending", commit: null, epoch: 1, at: 102 },
    ];
    const res = rebuildTier2(tier2Base(), { kind: "merge_continue", checkpoints: cps }, null);
    expect(res.files.some((f) => f.name === "spec.md")).toBe(true);
    const issueNames = res.files.filter((f) => f.name.startsWith("issues/")).map((f) => f.name);
    expect(issueNames).toEqual(["issues/01-api.md", "issues/02-ui.md"]);

    const f1 = res.files.find((f) => f.name === "issues/01-api.md")!;
    expect(f1.text).toContain("dependencies: []");
    expect(f1.text).toContain("# 01: Build API");

    const f2 = res.files.find((f) => f.name === "issues/02-ui.md")!;
    expect(f2.text).toContain("# 02: Build UI");
    expect(f2.text).toContain("**Blocked by:** 01");

    const parsed = parseBundle("tier2", res.files, null);
    expect(parsed.errors).toEqual([]);
    expect(parsed.manifest?.steps.map((s) => s.n)).toEqual([1, 2]);
  });

  it("split expands step_n into K parts, inherits model/requirements and gate on part 1, preserves spec_path", () => {
    const files = tier2Base().filter((f) => f.name !== "spec.md");
    const res = rebuildTier2(
      files,
      {
        kind: "split",
        stepN: 2,
        parts: [
          { title: "API Core", body: "Implement core endpoints." },
          { title: "API Validation", body: "Add zod schemas." },
        ],
      },
      "docs/spec.md",
    );

    const issueNames = res.files.filter((f) => f.name.startsWith("issues/")).map((f) => f.name);
    expect(issueNames).toEqual([
      "issues/01-setup.md",
      "issues/02-api-core.md",
      "issues/03-api-validation.md",
      "issues/04-ui.md",
    ]);

    const p1 = res.files.find((f) => f.name === "issues/02-api-core.md")!;
    expect(p1.text).toContain("model: claude:opus");
    expect(p1.text).toContain("requirements: [REQ-2, REQ-3]");
    expect(p1.text).toContain("gate_level: 4");
    expect(p1.text).toContain("dependencies: [01]");
    expect(p1.text).toContain("# 02: API Core");

    const p2 = res.files.find((f) => f.name === "issues/03-api-validation.md")!;
    expect(p2.text).toContain("model: claude:opus");
    expect(p2.text).toContain("requirements: [REQ-2, REQ-3]");
    expect(p2.text).not.toContain("gate_level:");
    expect(p2.text).not.toContain("gate:");
    expect(p2.text).toContain("dependencies: [02]");

    const s4 = res.files.find((f) => f.name === "issues/04-ui.md")!;
    expect(s4.text).toContain("# 04: Build UI");
    expect(s4.text).toContain("**Blocked by:** 01, 03");

    const parsed = parseBundle("tier2", res.files, "docs/spec.md");
    expect(parsed.errors).toEqual([]);
    expect(parsed.manifest?.spec_path).toBe("docs/spec.md");
    expect(parsed.manifest?.steps.length).toBe(4);
  });
});

describe("plan-rebuild: tier3", () => {
  it("merge_continue filters completed steps, renumbers S1..SM, drops exclusive old task files, keeps shared ones", () => {
    const cps: CheckpointInput[] = [
      { n: 1, title: "Setup DB", state: "completed", commit: "abc", epoch: 1, at: 10 },
      { n: 2, title: "Build API", state: "failed", commit: null, epoch: 1, at: 11 },
      { n: 3, title: "Build UI", state: "pending", commit: null, epoch: 1, at: 12 },
    ];
    const res = rebuildTier3(tier3Base(), { kind: "merge_continue", checkpoints: cps }, "docs/spec.md");
    expect(res.files.some((f) => f.name === "tasks/T001-setup-db.md")).toBe(false);
    expect(res.files.some((f) => f.name === "tasks/T002-api-core.md")).toBe(true);
    expect(res.files.some((f) => f.name === "tasks/T004-build-ui.md")).toBe(true);

    const plan = res.files.find((f) => f.name === "PLAN.md")!;
    expect(plan.text).toContain("- S1 - Build API (T002+T003) gate: G3");
    expect(plan.text).toContain("- S2 - Build UI (T004)");
    expect(plan.text).not.toContain("Setup DB");

    const parsed = parseBundle("tier3", res.files, "docs/spec.md");
    expect(parsed.errors).toEqual([]);
    expect(parsed.manifest?.spec_path).toBe("docs/spec.md");
  });

  it("split allocates T<max+1>.., inherits model/requirements and gate on part 1, drops exclusive replaced files, keeps shared", () => {
    // Make T003 shared with S3 so T002 is dropped but T003 is kept.
    const files = tier3Base().map((f) =>
      f.name === "PLAN.md"
        ? { ...f, text: f.text.replace("- S3 - Build UI (T004)", "- S3 - Build UI (T003+T004)") }
        : f,
    );
    const res = rebuildTier3(
      files,
      {
        kind: "split",
        stepN: 2,
        parts: [
          { title: "API Core", body: "Core part." },
          { title: "API Auth", body: "Auth part." },
        ],
      },
      "docs/spec.md",
    );

    expect(res.files.some((f) => f.name === "tasks/T002-api-core.md")).toBe(false);
    expect(res.files.some((f) => f.name === "tasks/T003-api-auth.md")).toBe(true);
    expect(res.files.some((f) => f.name === "tasks/T005-api-core.md")).toBe(true);
    expect(res.files.some((f) => f.name === "tasks/T006-api-auth.md")).toBe(true);

    const t5 = res.files.find((f) => f.name === "tasks/T005-api-core.md")!;
    expect(t5.text).toContain("model: claude:opus");
    expect(t5.text).toContain("requirements: [REQ-2]");
    expect(t5.text).toContain("gate: G3");

    const t6 = res.files.find((f) => f.name === "tasks/T006-api-auth.md")!;
    expect(t6.text).toContain("model: claude:opus");
    expect(t6.text).toContain("requirements: [REQ-2]");
    expect(t6.text).not.toContain("gate:");

    const plan = res.files.find((f) => f.name === "PLAN.md")!;
    expect(plan.text).toContain("- S2 - API Core (T005) gate: G3");
    expect(plan.text).toContain("- S3 - API Auth (T006)");
    expect(plan.text).toContain("- S4 - Build UI (T003+T004)");

    const parsed = parseBundle("tier3", res.files, "docs/spec.md");
    expect(parsed.errors).toEqual([]);
    expect(parsed.manifest?.spec_path).toBe("docs/spec.md");
  });

  it("auto mode strips trailing (T...) and gate: tokens from tier3 split titles", () => {
    const res = rebuildTier3(
      tier3Base(),
      {
        kind: "split",
        stepN: 2,
        mode: "auto",
        parts: [
          { title: "API Core (T999) gate: G4" },
          { title: "API Auth gate: G3 (T010)" },
        ],
      },
      null,
    );
    const plan = res.files.find((f) => f.name === "PLAN.md")!;
    expect(plan.text).toContain("- S2 - API Core (T005) gate: G3");
    expect(plan.text).toContain("- S3 - API Auth (T006)");
    expect(parseBundle("tier3", res.files, null).errors).toEqual([]);
  });
});

describe("plan-rebuild: legacy plan", () => {
  const legacy = [
    "# My Plan",
    "",
    "- S1 - Setup",
    "- S2 - Implement feature",
    "- S3 - Verify",
    "",
  ].join("\n");

  it("merge_continue filters completed steps and renumbers S1..SM", () => {
    const cps: CheckpointInput[] = [
      { n: 1, state: "completed", commit: "aaa", epoch: 1, at: 1 },
      { n: 2, state: "failed", commit: null, epoch: 1, at: 2 },
      { n: 3, state: "pending", commit: null, epoch: 1, at: 3 },
    ];
    const res = rebuildLegacyPlan(legacy, { kind: "merge_continue", checkpoints: cps });
    expect(res.planText).toContain("# My Plan");
    expect(res.planText).toContain("- S1 - Implement feature");
    expect(res.planText).toContain("- S2 - Verify");
    expect(res.planText).not.toContain("Setup");
    expect(parsePlan(res.planText).errors).toEqual([]);
  });

  it("split indents multi-line part.body by 2 spaces so - S<d> lines do not trigger parsePlan errors", () => {
    const res = rebuildLegacyPlan(legacy, {
      kind: "split",
      stepN: 2,
      parts: [
        {
          title: "Part A",
          body: "Details line 1\n- S99 - looks like a step\n\nDetails line 2",
        },
        {
          title: "Part B",
          body: "- S1 - another tricky line",
        },
      ],
    });
    expect(res.planText).toContain("- S2 - Part A\n  Details line 1\n  - S99 - looks like a step\n\n  Details line 2");
    expect(res.planText).toContain("- S3 - Part B\n  - S1 - another tricky line");
    expect(res.planText).toContain("- S4 - Verify");
    const parsed = parsePlan(res.planText);
    expect(parsed.errors).toEqual([]);
    expect(parsed.steps.map((s) => s.n)).toEqual([1, 2, 3, 4]);
  });
});

describe("plan-rebuild: buildSplitCheckpoints", () => {
  it("preserves completed < stepN, shifts completed > stepN by +K-1 with original commit/epoch/at, and resets split/incomplete to pending", () => {
    const oldCps: CheckpointInput[] = [
      { n: 1, title: "One", state: "completed", commit: "sha1", epoch: 2, at: 1000 },
      { n: 2, title: "Two", state: "failed", commit: "oldbad", epoch: 2, at: 1001 },
      { n: 3, title: "Three", state: "working", commit: "oldwork", epoch: 2, at: 1002 },
      { n: 4, title: "Four", state: "completed", commit: "sha4", epoch: 3, at: 1003 },
    ];
    const next = buildSplitCheckpoints(oldCps, 2, ["Two A", "Two B", "Two C"], 5, 9999);
    expect(next).toEqual([
      { n: 1, title: "One", state: "completed", commit: "sha1", epoch: 2, at: 1000 },
      { n: 2, title: "Two A", state: "pending", commit: null, epoch: 5, at: 9999 },
      { n: 3, title: "Two B", state: "pending", commit: null, epoch: 5, at: 9999 },
      { n: 4, title: "Two C", state: "pending", commit: null, epoch: 5, at: 9999 },
      { n: 5, title: "Three", state: "pending", commit: null, epoch: 5, at: 9999 },
      { n: 6, title: "Four", state: "completed", commit: "sha4", epoch: 3, at: 1003 },
    ]);
  });
});

describe("plan-rebuild: negative validation", () => {
  it("rejects trailing (T...) or gate: tokens on tier3 manual split", () => {
    expect(() =>
      rebuildTier3(tier3Base(), {
        kind: "split",
        stepN: 2,
        mode: "manual",
        parts: [{ title: "Part A (T009)" }, { title: "Part B" }],
      }),
    ).toThrow(PlanRebuildError);

    expect(() =>
      rebuildTier3(tier3Base(), {
        kind: "split",
        stepN: 2,
        mode: "manual",
        parts: [{ title: "Part A gate: G3" }, { title: "Part B" }],
      }),
    ).toThrow(PlanRebuildError);
  });

  it("rejects newlines or >200 Unicode code points in titles", () => {
    expect(() =>
      rebuildLegacyPlan("- S1 - A\n- S2 - B\n", {
        kind: "split",
        stepN: 1,
        parts: [{ title: "Line1\nLine2" }, { title: "Ok" }],
      }),
    ).toThrow(PlanRebuildError);

    expect(() =>
      rebuildTier2(tier2Base(), {
        kind: "split",
        stepN: 1,
        parts: [{ title: "Line1\u2028Line2" }, { title: "Ok" }],
      }),
    ).toThrow(PlanRebuildError);

    const tooLong = "😀".repeat(201);
    expect(() =>
      rebuildLegacyPlan("- S1 - A\n", {
        kind: "split",
        stepN: 1,
        parts: [{ title: tooLong }, { title: "Ok" }],
      }),
    ).toThrow(PlanRebuildError);

    // Exactly 200 multi-byte code points is accepted.
    const exact200 = "😀".repeat(200);
    const ok = rebuildLegacyPlan("- S1 - A\n", {
      kind: "split",
      stepN: 1,
      parts: [{ title: exact200 }, { title: "Ok" }],
    });
    expect(parsePlan(ok.planText).errors).toEqual([]);
  });

  it("rejects splits exceeding LIMITS.planMaxSteps (12)", () => {
    const eleven = Array.from({ length: 11 }, (_, i) => `- S${i + 1} - Step ${i + 1}`).join("\n") + "\n";
    expect(() =>
      rebuildLegacyPlan(eleven, {
        kind: "split",
        stepN: 11,
        parts: [{ title: "A" }, { title: "B" }, { title: "C" }],
      }),
    ).toThrow(PlanRebuildError);
  });
});
