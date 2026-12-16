// which plan-bundle gates the owner approved in a run. Pure.
// The marker must match the text the worker posts: worker/stepmode.py StepMode._gate ("Gate G3|G4 before S<n>: ...").
// Keep the two in step.
//
// Gate asks use worker-only kind `gate` (never run-token `question`), so an agent cannot pre-arm a gate-shaped question.
export const GATE_ASK_RX = /^Gate G[34] before S(\d+):/;

export type GateEvent = { kind: string; text: string };

export function gateApprovals(events: GateEvent[]): number[] {
  const out = new Set<number>();
  let pending: number | null = null;
  for (const e of events) {
    if (e.kind === "gate") {
      const m = GATE_ASK_RX.exec(e.text);
      if (m) pending = Number(m[1]); // a later gate ask replaces an unanswered one
    } else if (e.kind === "answer" && pending !== null) {
      if (e.text.trim().toLowerCase() === `approve s${pending}`) out.add(pending);
      pending = null;
    }
  }
  return [...out].sort((a, b) => a - b);
}
