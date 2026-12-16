"use strict";
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");

const html = fs.readFileSync(path.join(__dirname, "..", "app", "src", "main", "assets", "index.html"), "utf8");

function csp() {
  const m = html.match(/<meta\s+http-equiv="Content-Security-Policy"\s+content="([^"]*)"\s*\/?>/i);
  assert.ok(m, "index.html has a CSP meta tag");
  const out = {};
  for (const part of m[1].split(";")) {
    const [name, ...vals] = part.trim().split(/\s+/);
    if (name) out[name] = vals;
  }
  return { raw: m[1], d: out };
}

test("CSP meta exists, comes before any script or stylesheet, and starts from default-src 'none'", () => {
  const { d } = csp();
  assert.deepStrictEqual(d["default-src"], ["'none'"]);
  const at = html.search(/<meta\s+http-equiv="Content-Security-Policy"/i);
  assert.ok(at >= 0 && at < html.search(/<(script|link)\b/i));
});

test("CSP has no unsafe-eval, no remote origin, no wildcard", () => {
  const { raw } = csp();
  assert.ok(!raw.includes("unsafe-eval"));
  assert.ok(!/https?:|wss?:|\/\/|\*/.test(raw), `remote origin or wildcard in: ${raw}`);
});

test("CSP blocks network from the page and inline scripts", () => {
  const { d } = csp();
  assert.deepStrictEqual(d["connect-src"], ["'none'"]);
  assert.deepStrictEqual(d["script-src"], ["'self'"]);
  assert.ok(!d["script-src"].includes("'unsafe-inline'"));
  assert.deepStrictEqual(d["img-src"], ["'self'", "data:"]);
  assert.deepStrictEqual(d["base-uri"], ["'none'"]);
  assert.deepStrictEqual(d["object-src"], ["'none'"]);
});

test("index.html has no inline script or inline event handler", () => {
  const scripts = [...html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)];
  for (const [, attrs, body] of scripts) {
    assert.match(attrs, /\bsrc="[^":/]+\.js"/, "script loads a local file");
    assert.strictEqual(body.trim(), "");
  }
  assert.ok(!/\son[a-z]+\s*=/i.test(html.replace(/aria-[a-z-]+="[^"]*"/g, "")));
});
