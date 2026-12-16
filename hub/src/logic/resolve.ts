// Resolve the run triple (runner, agent, model) at run start.
// Runner chain: override > task > project.default_runner.
// Agent and model chain: override > task > project.runner_config[runner].
// An override that changes the runner drops the task agent and model unless
// the override sets them. Device and web scopes may not set `model`.
import { NAME_REGEX } from "../generated/schema";

export type Scope = "owner" | "device" | "web" | (string & {});
export type TaskRef = { runner: string | null; agent: string | null; model: string | null };
export type ProjectRef = {
  default_runner: string | null;
  runner_config?: Record<string, { agent?: string | null; model?: string | null }> | null;
};
export type Override = { runner?: string | null; agent?: string | null; model?: string | null };
export type Triple = { runner: string; agent: string | null; model: string | null };
export type ResolveResult =
  | { ok: true; triple: Triple }
  | {
      ok: false;
      error: "forbidden" | "invalid";
      field: "scope" | "model" | "project" | "runner" | "agent";
    };

const NAME_RX = new RegExp(NAME_REGEX);
const isSet = (v: unknown): v is string => v !== undefined && v !== null;

export function resolveTriple(
  task: TaskRef,
  project: ProjectRef | null,
  override: Override | null | undefined,
  scope: Scope,
): ResolveResult {
  const ov = override ?? {};
  if (scope !== "owner" && scope !== "device" && scope !== "web") {
    return { ok: false, error: "forbidden", field: "scope" };
  }
  if (scope !== "owner" && isSet(ov.model)) return { ok: false, error: "forbidden", field: "model" };
  if (!project) return { ok: false, error: "invalid", field: "project" };

  const taskRunner = task.runner ?? project.default_runner ?? null;
  const runner = ov.runner ?? taskRunner;
  if (!isSet(runner) || !NAME_RX.test(runner)) return { ok: false, error: "invalid", field: "runner" };

  const changed = isSet(ov.runner) && ov.runner !== taskRunner;
  const cfg = project.runner_config?.[runner] ?? null;
  const agent = ov.agent ?? (changed ? null : task.agent) ?? cfg?.agent ?? null;
  const model = ov.model ?? (changed ? null : task.model) ?? cfg?.model ?? null;
  if (agent !== null && !NAME_RX.test(agent)) return { ok: false, error: "invalid", field: "agent" };
  if (model !== null && !NAME_RX.test(model)) return { ok: false, error: "invalid", field: "model" };
  return { ok: true, triple: { runner, agent, model } };
}
