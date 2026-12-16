// One time source. Tests move it with setClock; the setter does nothing unless env.DEV_CLOCK === "1".
// Never set DEV_CLOCK in a deployed config.

let override: number | null = null;

export function nowMs(): number {
  return override ?? Date.now();
}

/** ISO-8601 UTC with milliseconds and Z. */
export function nowIso(): string {
  return new Date(nowMs()).toISOString();
}

/** Test only. Pass null to return to real time. Returns true when the setter took effect. */
export function setClock(env: { DEV_CLOCK?: string }, ms: number | null): boolean {
  if (env.DEV_CLOCK !== "1") return false;
  override = ms;
  return true;
}
