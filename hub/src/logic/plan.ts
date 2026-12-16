// Parse the plan doc: lines `- Sn - title`, max 12 steps.
// Pure. Other lines (headings, prose, blank) are ignored. A line that starts
// like a step (`- S<digit>`) but breaks the format is an error.
import { LIMITS } from "../generated/schema";

export type PlanStep = { n: number; title: string };
export type PlanError =
  | "bad_line" // starts like a step but does not match `- Sn - title`
  | "bad_number" // n outside 1..planMaxSteps
  | "duplicate_number"
  | "title_too_long" // over nameChars code points
  | "too_many_steps"; // more than planMaxSteps step lines

const STEP_RX = /^- S(\d+) - (\S.*)$/;
const STEP_START_RX = /^- S\d/;

export function parsePlan(text: string): { steps: PlanStep[]; errors: PlanError[] } {
  const steps: PlanStep[] = [];
  const errors = new Set<PlanError>();
  const seen = new Set<number>();
  let lines = 0;
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trimEnd();
    if (!STEP_START_RX.test(line)) continue;
    lines += 1;
    const m = STEP_RX.exec(line);
    if (!m) {
      errors.add("bad_line");
      continue;
    }
    const n = Number(m[1]);
    const title = m[2];
    if (!Number.isSafeInteger(n) || n < 1 || n > LIMITS.planMaxSteps) {
      errors.add("bad_number");
      continue;
    }
    if (seen.has(n)) {
      errors.add("duplicate_number");
      continue;
    }
    if ([...title].length > LIMITS.nameChars) {
      errors.add("title_too_long");
      continue;
    }
    seen.add(n);
    steps.push({ n, title });
  }
  if (lines > LIMITS.planMaxSteps) errors.add("too_many_steps");
  return { steps, errors: [...errors].sort() };
}
