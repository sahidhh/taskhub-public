// Ready check. Pure: the caller loads the data, this decides.
// Reason codes are stable strings, listed in rule order. An undone blocker does
// not fail the check; it sets `queued_reason` ("waiting for #12").
import { KEY_LIKE_REGEX, LIMITS, NAME_REGEX } from "../generated/schema";
import { parsePlan, type PlanError } from "./plan";

export type ReadyReason =
  | "not_delegated" | "no_project" | "project_missing" | "no_repo"
  | "bad_runner" | "bad_agent" | "bad_model" // rule 1
  | "no_done_when" // rule 2
  | "no_spec" | "no_plan" | "plan_conflict" // rule 3
  | "too_many_steps" | "plan_invalid" | "too_large" // rule 4
  | "unknown_check" // rule 5
  | "unknown_blocker" // rule 6
  | "key_like" // rule 7
  | "private"; // rule 8

export type ReadyInput = {
  task: {
    name?: string | null;
    delegate: true | null;
    project: string | null;
    private: boolean;
    done_when: string | null;
    body?: string | null;
    checks: string[];
    blocked_by: string[];
  };
  /** null = the task points to a project that does not exist. */
  project: { repo: string | null; checks: Record<string, string>; repo_plan?: boolean } | null;
  triple: { runner: string | null; agent: string | null; model: string | null };
  spec: string | null;
  plan: string | null;
  /** The plan bundle of the task, or null/absent when it has none. */
  bundle?: {
    layout: string;
    spec_path: string | null;
    spec_text: string | null;
    steps_error: PlanError[] | null;
    step_count: number;
    total_bytes: number;
    texts: string[];
  } | null;
  /** Blocker id -> its task, or null when no such task. */
  blockers: Record<string, { status: string | null; code: number | null } | null>;
};
export type ReadyResult = { ok: boolean; reasons: ReadyReason[]; queued_reason: string | null };

const NAME_RX = new RegExp(NAME_REGEX);
const KEY_RX = new RegExp(KEY_LIKE_REGEX);
const blank = (s: string | null | undefined) => s === null || s === undefined || s.trim() === "";
const nbytes = (s: string) => new TextEncoder().encode(s).length;

export function readyCheck(input: ReadyInput): ReadyResult {
  const { task, project, triple, spec, plan, blockers } = input;
  const bundle = input.bundle ?? null;
  const reasons: ReadyReason[] = [];

  // Rule 1
  if (task.delegate !== true) reasons.push("not_delegated");
  if (task.project === null || task.project === undefined) reasons.push("no_project");
  else if (!project) reasons.push("project_missing");
  else if (blank(project.repo)) reasons.push("no_repo");
  if (typeof triple.runner !== "string" || !NAME_RX.test(triple.runner)) reasons.push("bad_runner");
  if (triple.agent !== null && !NAME_RX.test(triple.agent)) reasons.push("bad_agent");
  if (triple.model !== null && !NAME_RX.test(triple.model)) reasons.push("bad_model");
  // Rule 2
  if (blank(task.done_when)) reasons.push("no_done_when");
  // Rule 3
  const repoPlan = project?.repo_plan === true;
  // a bundle spec.md or a bundle spec_path also counts as the spec.
  const bundleSpec = bundle !== null && (!blank(bundle.spec_text) || !blank(bundle.spec_path));
  if (blank(spec) && !bundleSpec) reasons.push("no_spec");
  if (bundle && !blank(plan)) reasons.push("plan_conflict");
  else if (blank(plan) && !bundle && !repoPlan) reasons.push("no_plan");
  // Rule 4
  if (bundle) {
    const errs = bundle.steps_error ?? [];
    const tooMany = errs.includes("too_many_steps") || bundle.step_count > LIMITS.planMaxSteps;
    if (tooMany) reasons.push("too_many_steps");
    if (errs.some((e) => e !== "too_many_steps" && !(tooMany && e === "bad_number")) || bundle.step_count === 0) {
      reasons.push("plan_invalid");
    }
  } else if (!blank(plan)) {
    const parsed = parsePlan(plan as string);
    const tooMany = parsed.errors.includes("too_many_steps");
    if (tooMany) reasons.push("too_many_steps");
    // Step 13 and up also give bad_number; the count reason already covers them.
    const other = parsed.errors.filter((e) => e !== "too_many_steps" && !(tooMany && e === "bad_number"));
    if (other.length > 0 || parsed.steps.length === 0) {
      reasons.push("plan_invalid");
    }
  }
  if (
    nbytes(spec ?? "") + nbytes(plan ?? "") > LIMITS.specPlusPlanBytes ||
    (bundle && bundle.total_bytes > LIMITS.planBundleBytes)
  ) {
    reasons.push("too_large");
  }
  // Rule 5
  if (project && task.checks.some((c) => !Object.hasOwn(project.checks, c))) {
    reasons.push("unknown_check");
  }
  // Rule 6
  const waiting: string[] = [];
  let missing = false;
  for (const id of task.blocked_by) {
    const b = Object.hasOwn(blockers, id) ? blockers[id] : null;
    if (!b) missing = true;
    else if (b.status !== "done") waiting.push(`#${b.code ?? id}`);
  }
  if (missing) reasons.push("unknown_blocker");
  // Rule 7
  const texts = [task.name, task.done_when, task.body, spec, plan, ...(bundle?.texts ?? [])];
  if (texts.some((t) => typeof t === "string" && KEY_RX.test(t))) reasons.push("key_like");
  // Rule 8
  if (task.private !== false) reasons.push("private");

  return {
    ok: reasons.length === 0,
    reasons,
    queued_reason: waiting.length ? `waiting for ${waiting.join(", ")}` : null,
  };
}
