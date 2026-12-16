// Plan bundle parsing (spec plan-bundles, Interfaces: layouts, manifest). Pure.
// tier3 happy path, task-file rules, gates, models and names.
import { LIMITS, NAME_REGEX } from "../generated/schema";
import { parsePlan, type PlanError } from "./plan";

export type BundleFile = { name: string; text: string };
export type BundleStep = {
  n: number;
  title: string;
  files: string[];
  gate: "G3" | "G4" | null;
  model: string | null;
  requirements: string[];
};
export type BundleManifest = { layout: "tier2" | "tier3"; spec_path: string | null; steps: BundleStep[] };
export type BundleProblem = { file: string; line: number; code: string };

// "title (+) gate: G3": both suffixes are optional. The gate token is checked later (bad_gate).
const SUFFIX_RX = /^(.*?)(?: \((T\d+(?:\+T\d+)*)\))?(?: gate: (\S+))?$/;
const GATE_RX = /^G[0-4]$/;
const GATE_ORDER = ["G0", "G1", "G2", "G3", "G4"];
const SPEC_RX = /^Spec:\s*(\S+)/;
const PLAN_ERRORS = ["bad_line", "bad_number", "duplicate_number", "title_too_long", "too_many_steps"];
/** Advice for a too_many_steps problem; the route puts it in the message. */
export const CHAIN_ADVICE = "A bundle has at most 12 steps. Split the work into chained tasks with blocked_by.";

type Front = Record<string, { value: string; line: number }>;
/** Frontmatter keys with their 1-based line. A trailing ` # comment` is dropped. */
const frontmatter = (text: string): Front => {
  const lines = text.split(/\r?\n/);
  const out: Front = {};
  if (lines[0] !== "---") return out;
  for (let i = 1; i < lines.length && lines[i] !== "---"; i++) {
    const m = /^([A-Za-z_]+):\s*(.*)$/.exec(lines[i]);
    if (m) out[m[1]] = { value: m[2].replace(/\s+#.*$/, "").trim(), line: i + 1 };
  }
  return out;
};
const LEVEL_RX = /^[0-4]$/;
/** Frontmatter `gate: G<N>` and the old `gate_level: N`. Both count; the caller takes the highest. A bad value is bad_gate, never ignored. */
const taskGates = (fm: Front, file: string, gates: string[], problems: BundleProblem[]): void => {
  if (fm.gate) {
    if (GATE_RX.test(fm.gate.value)) gates.push(fm.gate.value);
    else problems.push({ file, line: fm.gate.line, code: "bad_gate" });
  }
  if (fm.gate_level) {
    if (LEVEL_RX.test(fm.gate_level.value)) gates.push(`G${fm.gate_level.value}`);
    else problems.push({ file, line: fm.gate_level.line, code: "bad_gate" });
  }
};
const listOf = (v: string | undefined): string[] => {
  const m = v === undefined ? null : /^\[(.*)\]$/.exec(v);
  return m ? m[1].split(",").map((x) => x.trim()).filter(Boolean) : [];
};
const NAME_RX_ONE = new RegExp(NAME_REGEX);
/** "<runner>:<model>": split at the first colon, each part matches NAME_REGEX. */
export const goodModel = (v: string): boolean => {
  const i = v.indexOf(":");
  return i > 0 && NAME_RX_ONE.test(v.slice(0, i)) && NAME_RX_ONE.test(v.slice(i + 1));
};

const HEADING_RX = /^# ([0-9]+): ([^\n\r\u2028\u2029]*)$/;
const BLOCKED_RX = /^\*\*Blocked by:\*\*[ \t]*([^\n\r\u2028\u2029]*)$/;
const DIGITS_RX = /[0-9]+/g;
const ISSUE_RX = /^issues\/[^/]+\.md$/;
const noZeros = (d: string): string => d.replace(/^0+(?=[0-9])/, "");

/** Tier2 (spec: Bundle layouts). The issues are the steps; spec_path comes from the push, not from a file. */
function parseTier2(files: BundleFile[], specPath: string | null, knownPairs: ReadonlySet<string> | null): { manifest: BundleManifest | null; errors: BundleProblem[] } {
  const problems: BundleProblem[] = [];
  const hasSpecFile = files.some((f) => f.name === "spec.md");
  const hasSpecPath = specPath !== null && specPath !== "";
  if (hasSpecFile && hasSpecPath) problems.push({ file: "spec.md", line: 0, code: "spec_conflict" });
  else if (!hasSpecFile && !hasSpecPath) problems.push({ file: "spec.md", line: 0, code: "missing_spec" });
  if (hasSpecPath && !isBundleName(specPath)) problems.push({ file: "spec_path", line: 0, code: "bad_name" });
  const issues = files.filter((f) => ISSUE_RX.test(f.name)).sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
  if (issues.length === 0) problems.push({ file: "issues", line: 0, code: "no_steps" });
  else if (issues.length > LIMITS.planMaxSteps) problems.push({ file: "issues", line: 0, code: "too_many_steps" });
  if (problems.length) return { manifest: null, errors: problems };
  const base = (n: string) => n.slice("issues/".length, -".md".length);
  const numOf = (n: string) => /^([0-9]+)-/.exec(base(n))?.[1];
  const steps: BundleStep[] = [];
  issues.forEach((f, idx) => {
    const lines = f.text.split(/\r?\n/);
    const fm = frontmatter(f.text);
    let bodyStart = 0;
    if (lines[0] === "---") {
      bodyStart = lines.indexOf("---", 1);
      bodyStart = bodyStart < 0 ? lines.length : bodyStart + 1;
    }
    let title = base(f.name);
    let blocked: { text: string; line: number } | null = null;
    let headDone = false;
    for (let i = bodyStart; i < lines.length; i++) {
      const line = lines[i].trimEnd();
      if (!headDone && line.startsWith("# ")) {
        headDone = true;
        const hm = HEADING_RX.exec(line);
        if (hm && hm[2].trim() !== "") title = hm[2].trim();
      }
      if (blocked === null) {
        const bm = BLOCKED_RX.exec(line);
        if (bm) blocked = { text: bm[1], line: i + 1 };
      }
    }
    if (title.length > LIMITS.nameChars) problems.push({ file: f.name, line: 1, code: "title_too_long" });
    const gates: string[] = [];
    const reqs = listOf(fm.requirements?.value);
    taskGates(fm, f.name, gates, problems);
    let model: string | null = null;
    if (fm.model) {
      if (goodModel(fm.model.value)) {
        model = fm.model.value;
        if (knownPairs && !knownPairs.has(model)) problems.push({ file: f.name, line: fm.model.line, code: "unknown_model_pair" });
      } else problems.push({ file: f.name, line: fm.model.line, code: "bad_model" });
    }
    let deps: string[] = [];
    let depLine = 0;
    if (fm.dependencies) {
      deps = listOf(fm.dependencies.value);
      depLine = fm.dependencies.line;
    } else if (blocked && !blocked.text.startsWith("None")) {
      deps = blocked.text.match(DIGITS_RX) ?? [];
      depLine = blocked.line;
    }
    for (const dep of deps) {
      const at = /^[0-9]+$/.test(dep)
        ? issues.findIndex((o) => numOf(o.name) !== undefined && noZeros(numOf(o.name)!) === noZeros(dep))
        : issues.findIndex((o) => base(o.name) === dep.replace(/\.md$/, ""));
      if (at < 0 || at >= idx) {
        problems.push({ file: f.name, line: depLine, code: "dependency_order" });
        break;
      }
    }
    const top = gates.reduce((hi, g) => (GATE_ORDER.indexOf(g) > GATE_ORDER.indexOf(hi) ? g : hi), "G0");
    steps.push({ n: idx + 1, title, files: [f.name], gate: top === "G3" || top === "G4" ? top : null, model, requirements: [...new Set(reqs)].sort() });
  });
  if (problems.length) return { manifest: null, errors: problems };
  return { manifest: { layout: "tier2", spec_path: hasSpecPath ? specPath : null, steps }, errors: [] };
}

export function parseBundle(
  layout: "tier2" | "tier3",
  files: BundleFile[],
  givenSpecPath: string | null = null,
  knownPairs: ReadonlySet<string> | null = null,
): { manifest: BundleManifest | null; errors: BundleProblem[] } {
  if (layout === "tier2") return parseTier2(files, givenSpecPath, knownPairs);
  const plan = files.find((f) => f.name === "PLAN.md");
  if (!plan) return { manifest: null, errors: [{ file: "PLAN.md", line: 0, code: "no_steps" }] };
  const problems: BundleProblem[] = [];
  const parsed = parsePlan(plan.text);
  const tooMany = parsed.errors.includes("too_many_steps");
  for (const code of parsed.errors) {
    if (code === "bad_number" && tooMany) continue; // step 13 and up: the count problem covers them
    problems.push({ file: "PLAN.md", line: 0, code });
  }
  if (parsed.steps.length === 0 && problems.length === 0) problems.push({ file: "PLAN.md", line: 0, code: "no_steps" });
  const planLines = plan.text.split(/\r?\n/);
  const stepLine = new Map<number, number>();
  let specPath: string | null = null;
  planLines.forEach((raw, i) => {
    const line = raw.trimEnd();
    const sm = /^- S(\d+) - /.exec(line);
    if (sm && !stepLine.has(Number(sm[1]))) stepLine.set(Number(sm[1]), i + 1);
    const pm = specPath === null ? SPEC_RX.exec(line) : null;
    if (pm) {
      if (isBundleName(pm[1])) specPath = pm[1];
      else {
        specPath = "";
        problems.push({ file: "PLAN.md", line: i + 1, code: "bad_name" });
      }
    }
  });
  const steps: BundleStep[] = [];
  for (const s of parsed.steps) {
    const at = stepLine.get(s.n) ?? 0;
    const m = SUFFIX_RX.exec(s.title)!;
    const ids = m[2] ? m[2].split("+") : [];
    const taskFiles: BundleFile[] = [];
    for (const id of ids) {
      const hit = files.filter((f) => f.name.startsWith(`tasks/${id}-`) && f.name.endsWith(".md"));
      if (hit.length === 1) taskFiles.push(hit[0]);
      else problems.push({ file: "PLAN.md", line: at, code: "missing_task_file" });
    }
    const gates: string[] = [];
    if (m[3] !== undefined) {
      if (GATE_RX.test(m[3])) gates.push(m[3]);
      else problems.push({ file: "PLAN.md", line: at, code: "bad_gate" });
    }
    let model: string | null = null;
    const requirements = new Set<string>();
    for (const f of taskFiles) {
      const fm = frontmatter(f.text);
      for (const r of listOf(fm.requirements?.value)) requirements.add(r);
      taskGates(fm, f.name, gates, problems);
      if (fm.model) {
        if (!goodModel(fm.model.value)) problems.push({ file: f.name, line: fm.model.line, code: "bad_model" });
        else if (model !== null && model !== fm.model.value) problems.push({ file: f.name, line: fm.model.line, code: "model_conflict" });
        else {
          model = fm.model.value;
          if (knownPairs && !knownPairs.has(model)) problems.push({ file: f.name, line: fm.model.line, code: "unknown_model_pair" });
        }
      }
    }
    const top = gates.reduce((hi, g) => (GATE_ORDER.indexOf(g) > GATE_ORDER.indexOf(hi) ? g : hi), "G0");
    const gate = top === "G3" || top === "G4" ? top : null;
    steps.push({ n: s.n, title: m[1], files: taskFiles.map((f) => f.name), gate, model, requirements: [...requirements].sort() });
  }
  // Spec: Bundle layouts. A given spec_path (the push body or --spec-path) wins over the PLAN.md Spec line.
  if (givenSpecPath !== null && givenSpecPath !== "") {
    if (isBundleName(givenSpecPath)) specPath = givenSpecPath;
    else problems.push({ file: "spec_path", line: 0, code: "bad_name" });
  }
  if (problems.length) return { manifest: null, errors: problems };
  return { manifest: { layout, spec_path: specPath, steps }, errors: [] };
}

/** The plan parser codes among the problems, for the ready check (steps_error). */
export const planErrorCodes = (errors: BundleProblem[]): PlanError[] =>
  [...new Set(errors.map((e) => e.code).filter((c): c is PlanError => PLAN_ERRORS.includes(c)))].sort();

// Windows device names: the stem before the first dot, any case. COM10 and LPT0 are not reserved.
const RESERVED_RX = /^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$/i;
const SEG = "[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}";
const NAME_RX = new RegExp(`^${SEG}(/${SEG}){0,3}$`);
/** Bundle file name rule (spec: Name rule). The empty name is the legacy plan doc, so it fails here. */
export const isBundleName = (name: string): boolean =>
  name.length <= LIMITS.planPathChars && NAME_RX.test(name) && name.split("/").every((s) => !s.endsWith(".") && !RESERVED_RX.test(s.split(".")[0]));
