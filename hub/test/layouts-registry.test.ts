import { describe, expect, it } from "vitest";
import { PLAN_LAYOUTS } from "../src/generated/schema";
import { parseBundle } from "../src/logic/bundle";

describe("layout registry", () => {
  it("lists tier2 and tier3", () => {
    expect([...PLAN_LAYOUTS]).toEqual(["tier2", "tier3"]);
  });

  it.each([...PLAN_LAYOUTS])("parseBundle accepts the %s layout and has a branch for it", (layout) => {
    const { manifest, errors } = parseBundle(layout, []);
    expect(manifest).toBeNull();
    expect(errors.map((e) => e.code)).toContain("no_steps");
  });
});
