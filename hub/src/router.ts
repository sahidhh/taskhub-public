// Tiny method + path matcher with :params. No dependency.
import type { Principal } from "./auth";
import type { Env } from "./index";

export type Ctx = {
  request: Request;
  env: Env;
  ctx: ExecutionContext;
  url: URL;
  params: Record<string, string>;
  principal: Principal | null;
};
export type Handler = (c: Ctx) => Promise<Response>;

export type Matchable = { method: string; path: string };
export type Match<T extends Matchable> = { route: T; params: Record<string, string> };

const segs = (p: string) => p.split("/").filter((s) => s.length > 0);

/** Match a request to one route. A literal segment beats a :param, so `DELETE /devices/self` wins over `/devices/:id`. */
export function matchRoute<T extends Matchable>(
  routes: readonly T[],
  method: string,
  pathname: string,
): Match<T> | null {
  const parts = segs(pathname);
  let best: (Match<T> & { dynamic: number }) | null = null;
  for (const route of routes) {
    if (route.method !== method) continue;
    const pat = segs(route.path);
    if (pat.length !== parts.length) continue;
    const params: Record<string, string> = {};
    let dynamic = 0;
    let ok = true;
    for (let i = 0; i < pat.length; i++) {
      if (pat[i].startsWith(":")) {
        let v: string;
        try {
          v = decodeURIComponent(parts[i]);
        } catch {
          ok = false;
          break;
        }
        params[pat[i].slice(1)] = v;
        dynamic++;
      } else if (pat[i] !== parts[i]) {
        ok = false;
        break;
      }
    }
    if (ok && (best === null || dynamic < best.dynamic)) best = { route, params, dynamic };
  }
  return best ? { route: best.route, params: best.params } : null;
}

export function json(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "content-type": "application/json" },
  });
}
