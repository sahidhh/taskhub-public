// Pure plan & bundle rebuilders + checkpoint split helpers.
import { LIMITS } from "../generated/schema";
import { slug } from "../routes/runs-start";
import { parseBundle, type BundleFile, type BundleManifest } from "./bundle";
import { parsePlan, type PlanStep } from "./plan";

export type SplitPart = { title: string; body?: string | null };
export type RebuildMode = "manual" | "auto";
export type CheckpointInput = {
  n: number;
  title?: string;
  state: string;
  commit: string | null;
  epoch: number;
  at: number;
};
export type CheckpointOutput = {
  n: number;
  title: string;
  state: "completed" | "pending";
  commit: string | null;
  epoch: number;
  at: number;
};

export type RebuildOp =
  | { kind: "merge_continue"; checkpoints: readonly Pick<CheckpointInput, "n" | "state">[] }
  | { kind: "split"; stepN: number; parts: readonly SplitPart[]; mode?: RebuildMode };

export class PlanRebuildError extends Error {
  constructor(
    public readonly code: string,
    message: string,
  ) {
    super(message);
    this.name = "PlanRebuildError";
  }
}

const MAX_TITLE_CP = 200;
const NEWLINE_RX = /[\r\n\u2028\u2029]/;
const TIER3_SUFFIX_RX = /(?: \(T\d+(?:\+T\d+)*\)| gate: \S+)$/;
const ISSUE_RX = /^issues\/[^/]+\.md$/;
const TASK_FILE_RX = /^tasks\/T(\d+)-.*\.md$/;
const STEP_LINE_RX = /^- S(\d+) - (\S.*)$/;
const SUFFIX_RX = /^(.*?)(?: \((T\d+(?:\+T\d+)*)\))?(?: gate: (\S+))?$/;
const HEADING_RX = /^# ([0-9]+): ([^\n\r\u2028\u2029]*)$/;
const BLOCKED_RX = /^\*\*Blocked by:\*\*[ \t]*([^\n\r\u2028\u2029]*)$/;
const DIGITS_RX = /[0-9]+/g;
const noZeros = (d: string): string => d.replace(/^0+(?=[0-9])/, "");

function normalizeTitle(rawTitle: string, mode: RebuildMode, isTier3: boolean): string {
  if (mode !== "auto" && NEWLINE_RX.test(rawTitle)) {
    throw new PlanRebuildError("title_newlines", "Step title cannot contain newlines.");
  }
  let clean = rawTitle.replace(NEWLINE_RX, " ").replace(/\s+/g, " ").trim();
  if (isTier3) {
    if (mode === "auto") {
      while (TIER3_SUFFIX_RX.test(clean)) clean = clean.replace(TIER3_SUFFIX_RX, "").trim();
    } else if (TIER3_SUFFIX_RX.test(clean)) {
      throw new PlanRebuildError("tier3_suffix", "Step title cannot end with a task ID or gate token.");
    }
  }
  const cps = [...clean];
  if (mode === "auto" && cps.length > MAX_TITLE_CP) {
    clean = cps.slice(0, MAX_TITLE_CP).join("").trim();
  } else if (cps.length > MAX_TITLE_CP) {
    throw new PlanRebuildError("title_too_long", `Step title exceeds ${MAX_TITLE_CP} Unicode code points.`);
  }
  if (!clean) throw new PlanRebuildError("empty_title", "Step title cannot be empty.");
  return clean;
}

function assertSplitBounds(stepCount: number, stepN: number, parts: readonly SplitPart[]): void {
  if (!Number.isInteger(stepN) || stepN < 1 || stepN > stepCount) {
    throw new PlanRebuildError("invalid_step", `Step S${stepN} does not exist.`);
  }
  if (parts.length < 2) {
    throw new PlanRebuildError("too_few_parts", "Split requires at least 2 parts.");
  }
  if (stepCount - 1 + parts.length > LIMITS.planMaxSteps) {
    throw new PlanRebuildError("too_many_steps", `Splitting S${stepN} exceeds ${LIMITS.planMaxSteps} steps.`);
  }
}

function parseIssueMeta(text: string, fallbackSlug: string) {
  const lines = text.split(/\r?\n/);
  let bodyStart = 0;
  const fm: Record<string, string> = {};
  if (lines[0] === "---") {
    const end = lines.indexOf("---", 1);
    if (end >= 0) {
      for (let i = 1; i < end; i++) {
        const m = /^([A-Za-z_]+):\s*(.*)$/.exec(lines[i]);
        if (m) fm[m[1]] = m[2].replace(/\s+#.*$/, "").trim();
      }
      bodyStart = end + 1;
    }
  }
  let title = fallbackSlug;
  let headingIdx = -1;
  let blockedIdx = -1;
  let blockedText = "";
  for (let i = bodyStart; i < lines.length; i++) {
    const line = lines[i].trimEnd();
    if (headingIdx < 0 && line.startsWith("# ")) {
      headingIdx = i;
      const hm = HEADING_RX.exec(line);
      if (hm && hm[2].trim()) title = hm[2].trim();
    }
    if (blockedIdx < 0) {
      const bm = BLOCKED_RX.exec(line);
      if (bm) {
        blockedIdx = i;
        blockedText = bm[1];
      }
    }
  }
  return { lines, bodyStart, fm, title, headingIdx, blockedIdx, blockedText };
}

function extractDepTokens(fm: Record<string, string>, blockedText: string): string[] {
  if (fm.dependencies !== undefined) {
    const m = /^\[(.*)\]$/.exec(fm.dependencies);
    return m ? m[1].split(",").map((x) => x.trim()).filter(Boolean) : [];
  }
  if (blockedText && !blockedText.startsWith("None")) {
    return blockedText.match(DIGITS_RX) ?? [];
  }
  return [];
}

function remapDepList(
  rawDeps: string[],
  byNum: ReadonlyMap<string, number | null>,
  byStem: ReadonlyMap<string, number | null>,
): number[] {
  const mapped: number[] = [];
  for (const dep of rawDeps) {
    const hit = /^[0-9]+$/.test(dep) ? byNum.get(noZeros(dep)) : byStem.get(dep.replace(/\.md$/, ""));
    if (hit !== null && hit !== undefined) mapped.push(hit);
  }
  return [...new Set(mapped)].sort((a, b) => a - b);
}

/** Rebuild a tier2 bundle (`issues/*.md` + preserved `spec.md` / `spec_path`). */
export function rebuildTier2(
  files: readonly BundleFile[],
  op: RebuildOp,
  givenSpecPath: string | null = null,
): { files: BundleFile[]; manifest: BundleManifest } {
  const issues = files
    .filter((f) => ISSUE_RX.test(f.name))
    .sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
  if (issues.length === 0) throw new PlanRebuildError("no_steps", "No tier2 issue files found.");

  const nonIssues = files.filter((f) => !ISSUE_RX.test(f.name));
  const mapIndex = new Map<number, number | null>();

  if (op.kind === "merge_continue") {
    const cpByN = new Map(op.checkpoints.map((c) => [c.n, c]));
    let nextN = 1;
    for (let i = 1; i <= issues.length; i++) {
      if (cpByN.get(i)?.state === "completed") mapIndex.set(i, null);
      else mapIndex.set(i, nextN++);
    }
    if (nextN === 1) throw new PlanRebuildError("no_remaining_steps", "No incomplete steps remain.");
    if (nextN - 1 > LIMITS.planMaxSteps) {
      throw new PlanRebuildError("too_many_steps", `Bundle exceeds ${LIMITS.planMaxSteps} steps.`);
    }
  } else {
    assertSplitBounds(issues.length, op.stepN, op.parts);
    const k = op.parts.length;
    for (let i = 1; i <= issues.length; i++) {
      if (i < op.stepN) mapIndex.set(i, i);
      else if (i === op.stepN) mapIndex.set(i, op.stepN + k - 1);
      else mapIndex.set(i, i + k - 1);
    }
  }

  const byNum = new Map<string, number | null>();
  const byStem = new Map<string, number | null>();
  const metas = issues.map((f, idx) => {
    const base = f.name.slice("issues/".length, -".md".length);
    const nm = /^([0-9]+)-/.exec(base);
    const oldNum = nm ? nm[1] : null;
    const oldSlug = nm ? base.slice(nm[0].length) : base;
    const oldN = idx + 1;
    const target = mapIndex.get(oldN) ?? null;
    if (oldNum) byNum.set(noZeros(oldNum), target);
    byStem.set(base, target);
    return { f, oldN, oldSlug, meta: parseIssueMeta(f.text, base) };
  });

  const rebuiltIssues: BundleFile[] = [];
  for (const item of metas) {
    if (op.kind === "split" && item.oldN === op.stepN) {
      const mode = op.mode ?? "manual";
      const inheritedDeps = remapDepList(extractDepTokens(item.meta.fm, item.meta.blockedText), byNum, byStem);
      for (let j = 0; j < op.parts.length; j++) {
        const part = op.parts[j];
        const newN = op.stepN + j;
        const nn = String(newN).padStart(2, "0");
        const cleanTitle = normalizeTitle(part.title, mode, false);
        const deps = j === 0 ? inheritedDeps : [newN - 1];
        const fmLines = [`dependencies: [${deps.map((d) => String(d).padStart(2, "0")).join(", ")}]`];
        if (item.meta.fm.model) fmLines.push(`model: ${item.meta.fm.model}`);
        if (item.meta.fm.requirements) fmLines.push(`requirements: ${item.meta.fm.requirements}`);
        if (j === 0 && item.meta.fm.gate) fmLines.push(`gate: ${item.meta.fm.gate}`);
        if (j === 0 && item.meta.fm.gate_level) fmLines.push(`gate_level: ${item.meta.fm.gate_level}`);
        const body = part.body?.trim() ? part.body.trimEnd() : `Split from S${op.stepN}.`;
        rebuiltIssues.push({
          name: `issues/${nn}-${slug(cleanTitle)}.md`,
          text: `---\n${fmLines.join("\n")}\n---\n# ${nn}: ${cleanTitle}\n\n${body}\n`,
        });
      }
      continue;
    }

    const newN = mapIndex.get(item.oldN);
    if (newN === null || newN === undefined) continue;
    const nn = String(newN).padStart(2, "0");
    const lines = [...item.meta.lines];
    if (item.meta.headingIdx >= 0 && HEADING_RX.test(lines[item.meta.headingIdx].trimEnd())) {
      lines[item.meta.headingIdx] = `# ${nn}: ${item.meta.title}`;
    }
    const rawDeps = extractDepTokens(item.meta.fm, item.meta.blockedText);
    const mappedDeps = remapDepList(rawDeps, byNum, byStem);
    const formatted = mappedDeps.map((d) => String(d).padStart(2, "0"));
    if (item.meta.fm.dependencies !== undefined && lines[0] === "---") {
      const end = lines.indexOf("---", 1);
      for (let i = 1; i < end; i++) {
        if (/^dependencies:\s*/.test(lines[i])) {
          lines[i] = `dependencies: [${formatted.join(", ")}]`;
          break;
        }
      }
    } else if (item.meta.blockedIdx >= 0) {
      lines[item.meta.blockedIdx] = `**Blocked by:** ${formatted.length ? formatted.join(", ") : "None"}`;
    }
    rebuiltIssues.push({
      name: `issues/${nn}-${item.oldSlug || slug(item.meta.title)}.md`,
      text: lines.join("\n"),
    });
  }

  const nextFiles = [...nonIssues, ...rebuiltIssues];
  const parsed = parseBundle("tier2", nextFiles, givenSpecPath, null);
  if (!parsed.manifest || parsed.errors.length > 0) {
    throw new PlanRebuildError("invalid_bundle", `Rebuilt tier2 bundle is invalid: ${parsed.errors.map((e) => e.code).join(", ")}`);
  }
  return { files: nextFiles, manifest: parsed.manifest };
}

/** Rebuild a tier3 bundle (`PLAN.md` + `tasks/T*.md` + preserved `spec_path`). */
export function rebuildTier3(
  files: readonly BundleFile[],
  op: RebuildOp,
  givenSpecPath: string | null = null,
): { files: BundleFile[]; manifest: BundleManifest } {
  const baseline = parseBundle("tier3", [...files], givenSpecPath, null);
  if (!baseline.manifest || baseline.errors.length > 0) {
    throw new PlanRebuildError("invalid_bundle", `Input tier3 bundle is invalid: ${baseline.errors.map((e) => e.code).join(", ")}`);
  }
  const planFile = files.find((f) => f.name === "PLAN.md")!;
  const planLines = planFile.text.split(/\r?\n/);

  let maxT = 0;
  for (const f of files) {
    const m = TASK_FILE_RX.exec(f.name);
    if (m) maxT = Math.max(maxT, Number(m[1]));
  }
  for (const raw of planLines) {
    const sm = STEP_LINE_RX.exec(raw.trimEnd());
    if (!sm) continue;
    const suf = SUFFIX_RX.exec(sm[2]);
    if (suf?.[2]) {
      for (const tok of suf[2].split("+")) maxT = Math.max(maxT, Number(tok.slice(1)));
    }
  }

  const nextPlanLines: string[] = [];
  const createdTasks: BundleFile[] = [];
  const keptIds = new Set<string>();
  const droppedCandidateIds = new Set<string>();

  if (op.kind === "merge_continue") {
    const cpByN = new Map(op.checkpoints.map((c) => [c.n, c]));
    let nextN = 1;
    for (const raw of planLines) {
      const trimmed = raw.trimEnd();
      const sm = STEP_LINE_RX.exec(trimmed);
      if (!sm) {
        nextPlanLines.push(raw);
        continue;
      }
      const oldN = Number(sm[1]);
      if (cpByN.get(oldN)?.state === "completed") continue;
      nextPlanLines.push(`- S${nextN++} - ${sm[2]}`);
      const suf = SUFFIX_RX.exec(sm[2]);
      if (suf?.[2]) suf[2].split("+").forEach((id) => keptIds.add(id));
    }
    if (nextN === 1) throw new PlanRebuildError("no_remaining_steps", "No incomplete steps remain.");
    if (nextN - 1 > LIMITS.planMaxSteps) {
      throw new PlanRebuildError("too_many_steps", `Bundle exceeds ${LIMITS.planMaxSteps} steps.`);
    }
  } else {
    assertSplitBounds(baseline.manifest.steps.length, op.stepN, op.parts);
    const mode = op.mode ?? "manual";
    const oldStep = baseline.manifest.steps.find((s) => s.n === op.stepN)!;
    const k = op.parts.length;

    for (const raw of planLines) {
      const trimmed = raw.trimEnd();
      const sm = STEP_LINE_RX.exec(trimmed);
      if (!sm) {
        nextPlanLines.push(raw);
        continue;
      }
      const oldN = Number(sm[1]);
      const suf = SUFFIX_RX.exec(sm[2]);
      const ids = suf?.[2] ? suf[2].split("+") : [];
      if (oldN === op.stepN) {
        ids.forEach((id) => droppedCandidateIds.add(id));
        const stepGate = suf?.[3] ?? oldStep.gate;
        for (let j = 0; j < k; j++) {
          const part = op.parts[j];
          const cleanTitle = normalizeTitle(part.title, mode, true);
          const tid = `T${String(maxT + 1 + j).padStart(3, "0")}`;
          const gateSuffix = j === 0 && stepGate ? ` gate: ${stepGate}` : "";
          nextPlanLines.push(`- S${op.stepN + j} - ${cleanTitle} (${tid})${gateSuffix}`);
          const fm = [`id: ${tid}`];
          if (oldStep.model) fm.push(`model: ${oldStep.model}`);
          if (oldStep.requirements.length > 0) fm.push(`requirements: [${oldStep.requirements.join(", ")}]`);
          if (j === 0 && stepGate) fm.push(`gate: ${stepGate}`);
          const body = part.body?.trim() ? part.body.trimEnd() : `Split from S${op.stepN}.`;
          createdTasks.push({
            name: `tasks/${tid}-${slug(cleanTitle)}.md`,
            text: `---\n${fm.join("\n")}\n---\n# ${tid}: ${cleanTitle}\n\n${body}\n`,
          });
        }
      } else {
        ids.forEach((id) => keptIds.add(id));
        const newN = oldN > op.stepN ? oldN + k - 1 : oldN;
        nextPlanLines.push(`- S${newN} - ${sm[2]}`);
      }
    }
  }

  const nextFiles: BundleFile[] = [];
  for (const f of files) {
    if (f.name === "PLAN.md") {
      nextFiles.push({ name: "PLAN.md", text: nextPlanLines.join("\n") });
      continue;
    }
    const tm = TASK_FILE_RX.exec(f.name);
    if (tm) {
      const tid = `T${tm[1]}`;
      if (op.kind === "merge_continue") {
        if (keptIds.has(tid)) nextFiles.push(f);
      } else {
        if (!droppedCandidateIds.has(tid) || keptIds.has(tid)) nextFiles.push(f);
      }
      continue;
    }
    nextFiles.push(f);
  }
  nextFiles.push(...createdTasks);

  const parsed = parseBundle("tier3", nextFiles, givenSpecPath, null);
  if (!parsed.manifest || parsed.errors.length > 0) {
    throw new PlanRebuildError("invalid_bundle", `Rebuilt tier3 bundle is invalid: ${parsed.errors.map((e) => e.code).join(", ")}`);
  }
  return { files: nextFiles, manifest: parsed.manifest };
}

/** Rebuild a legacy `plan` text doc (`- S<n> - <title>`). */
export function rebuildLegacyPlan(
  planText: string,
  op: RebuildOp,
): { planText: string; steps: PlanStep[] } {
  const baseline = parsePlan(planText);
  if (baseline.errors.length > 0 || baseline.steps.length === 0) {
    throw new PlanRebuildError("invalid_plan", "Input legacy plan is invalid.");
  }
  const lines = planText.split(/\r?\n/);
  const out: string[] = [];

  if (op.kind === "merge_continue") {
    const cpByN = new Map(op.checkpoints.map((c) => [c.n, c]));
    let nextN = 1;
    for (const raw of lines) {
      const sm = STEP_LINE_RX.exec(raw.trimEnd());
      if (!sm) {
        out.push(raw);
        continue;
      }
      if (cpByN.get(Number(sm[1]))?.state === "completed") continue;
      out.push(`- S${nextN++} - ${sm[2]}`);
    }
    if (nextN === 1) throw new PlanRebuildError("no_remaining_steps", "No incomplete steps remain.");
  } else {
    assertSplitBounds(baseline.steps.length, op.stepN, op.parts);
    const mode = op.mode ?? "manual";
    const k = op.parts.length;
    for (const raw of lines) {
      const sm = STEP_LINE_RX.exec(raw.trimEnd());
      if (!sm) {
        out.push(raw);
        continue;
      }
      const oldN = Number(sm[1]);
      if (oldN === op.stepN) {
        for (let j = 0; j < k; j++) {
          const part = op.parts[j];
          const cleanTitle = normalizeTitle(part.title, mode, false);
          out.push(`- S${op.stepN + j} - ${cleanTitle}`);
          if (part.body && part.body.trim().length > 0) {
            for (const bodyLine of part.body.split(/\r?\n/)) {
              out.push(bodyLine.length > 0 ? `  ${bodyLine}` : "");
            }
          }
        }
      } else {
        const newN = oldN > op.stepN ? oldN + k - 1 : oldN;
        out.push(`- S${newN} - ${sm[2]}`);
      }
    }
  }

  const nextText = out.join("\n");
  const parsed = parsePlan(nextText);
  if (parsed.errors.length > 0 || parsed.steps.length === 0 || parsed.steps.length > LIMITS.planMaxSteps) {
    throw new PlanRebuildError("invalid_plan", `Rebuilt legacy plan is invalid: ${parsed.errors.join(", ")}`);
  }
  return { planText: nextText, steps: parsed.steps };
}

/** Build the post-split checkpoint list preserving completed rows before and after `stepN`. */
export function buildSplitCheckpoints(
  oldCheckpoints: readonly CheckpointInput[],
  stepN: number,
  newStepTitles: readonly string[],
  runEpoch: number,
  nowMs: number,
): CheckpointOutput[] {
  const k = newStepTitles.length;
  const out: CheckpointOutput[] = [];
  for (const cp of oldCheckpoints) {
    if (cp.n === stepN) continue;
    const newN = cp.n > stepN ? cp.n + k - 1 : cp.n;
    if (cp.state === "completed") {
      out.push({
        n: newN,
        title: cp.title ?? "",
        state: "completed",
        commit: cp.commit,
        epoch: cp.epoch,
        at: cp.at,
      });
    } else {
      out.push({
        n: newN,
        title: cp.title ?? "",
        state: "pending",
        commit: null,
        epoch: runEpoch,
        at: nowMs,
      });
    }
  }
  for (let j = 0; j < k; j++) {
    out.push({
      n: stepN + j,
      title: newStepTitles[j],
      state: "pending",
      commit: null,
      epoch: runEpoch,
      at: nowMs,
    });
  }
  return out.sort((a, b) => a.n - b.n);
}
