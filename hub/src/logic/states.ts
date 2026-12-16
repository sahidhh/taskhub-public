// Run state machine. One table: cause -> allowed (from, to).
// `from` null = the run does not exist yet (start).
export type RunState =
  | "queued" | "running" | "needs-input" | "review"
  | "failed" | "rejected" | "cancelled" | "done";
export type RunPhase = "run" | "plan" | "merge_close" | "merge_continue" | "split";
export const NON_RECOVERY_PHASES: readonly RunPhase[] = ["run", "plan"];
export const NON_RECOVERY_PHASES_SQL = "'run', 'plan'";
export const isRecoveryPhase = (phase: RunPhase): boolean => !NON_RECOVERY_PHASES.includes(phase);
export type Cause =
  | "start" | "claim" | "release" | "lease_expired" | "lease_lost_max" | "timeout"
  | "ask" | "answer" | "finish_review" | "finish_failed" | "auto_accept"
  | "accept" | "reject" | "cancel"
  | "resume" | "merge" | "merged" | "split" | "apply_split" | "recovery_abort" | "apply_plan";

export const RUN_STATES: readonly RunState[] = [
  "queued", "running", "needs-input", "review", "failed", "rejected", "cancelled", "done",
];
export const ENDED: readonly RunState[] = ["failed", "rejected", "cancelled", "done"];
export const TERMINAL: readonly RunState[] = ["rejected", "cancelled", "done"];

type Edge = readonly [RunState | null, RunState];
const TABLE: Record<Cause, readonly Edge[]> = {
  start: [[null, "queued"]],
  claim: [["queued", "running"]],
  release: [["running", "queued"]],
  lease_expired: [["running", "queued"]], // requeue, lost + 1
  lease_lost_max: [["running", "failed"]], // lease expired x max_attempts
  timeout: [["running", "failed"]],
  ask: [["running", "needs-input"]],
  answer: [["needs-input", "queued"]],
  finish_review: [["running", "review"]],
  finish_failed: [["running", "failed"]],
  auto_accept: [["running", "done"]], // project auto_accept only
  accept: [["review", "done"]],
  reject: [["review", "rejected"]],
  cancel: [
    ["queued", "cancelled"],
    ["running", "cancelled"],
    ["needs-input", "cancelled"],
    ["review", "cancelled"],
  ],
  resume: [
    ["review", "queued"],
    ["failed", "queued"],
  ],
  merge: [
    ["review", "queued"],
    ["failed", "queued"],
  ],
  merged: [["running", "done"]],
  split: [
    ["review", "queued"],
    ["failed", "queued"],
  ],
  apply_split: [["running", "queued"]],
  apply_plan: [["running", "done"]], // plan phase: spec_branch applied, run closes
  recovery_abort: [
    ["running", "review"],
    ["queued", "review"],
    ["needs-input", "review"],
  ],
};

export function canMove(from: RunState | null, to: RunState, cause: Cause): boolean {
  const rows = Object.hasOwn(TABLE, cause) ? TABLE[cause] : [];
  return rows.some(([f, t]) => f === from && t === to);
}
