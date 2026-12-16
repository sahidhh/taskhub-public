import { SELF } from "cloudflare:test";
import { expect, it } from "vitest";

it("returns 404 not_found JSON for an unknown path", async () => {
  const res = await SELF.fetch("http://x/v1/nope");
  expect(res.status).toBe(404);
  const body = (await res.json()) as Record<string, unknown>;
  expect(body.error).toBe("not_found");
  expect(typeof body.message).toBe("string");
});
