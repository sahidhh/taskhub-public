import { describe, expect, it } from "vitest";
import vectors from "../../schema/vectors/bundle.json";
import { isBundleName, parseBundle, type BundleFile, type BundleManifest, type BundleProblem } from "../src/logic/bundle";

type Row = { name: string; files: BundleFile[]; spec_path?: string; expect: { manifest?: BundleManifest; problems?: BundleProblem[] } };
const rows = (vectors as unknown as { tier2: Row[]; tier3: Row[] }).tier3;
const rows2 = (vectors as unknown as { tier2: Row[] }).tier2;

describe("tier3 bundle vectors", () => {
  it.each(rows.map((r) => [r.name, r] as const))("%s", (_n, r) => {
    const out = parseBundle("tier3", r.files, r.spec_path ?? null);
    if (r.expect.manifest) expect(out).toEqual({ manifest: r.expect.manifest, errors: [] });
    else expect(out).toEqual({ manifest: null, errors: r.expect.problems });
  });
});

describe("tier2 bundle vectors", () => {
  it.each(rows2.map((r) => [r.name, r] as const))("%s", (_n, r) => {
    const out = parseBundle("tier2", r.files, r.spec_path ?? null);
    if (r.expect.manifest) expect(out).toEqual({ manifest: r.expect.manifest, errors: [] });
    else expect(out).toEqual({ manifest: null, errors: r.expect.problems });
  });
});

describe("shared name vectors", () => {
  const names = (vectors as unknown as { names: { accept: string[]; reject: string[] } }).names;
  it.each(names.accept.map((n) => [n] as const))("accept %s", (n) => {
    expect(isBundleName(n)).toBe(true);
  });
  it.each(names.reject.map((n) => [n] as const))("reject %j", (n) => {
    expect(isBundleName(n)).toBe(false);
  });
});
