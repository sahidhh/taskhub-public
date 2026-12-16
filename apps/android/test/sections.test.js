"use strict";
// Section defs from the hub (T047): icon, color, KNOWN fallback, archived, escaping. Pure helpers only. Run: node --test test/
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const src = fs.readFileSync(path.join(__dirname, "..", "app", "src", "main", "assets", "app.js"), "utf8");
const block = src.slice(src.indexOf("/* pure:start */"), src.indexOf("/* pure:end */"));
const f = vm.runInNewContext(`${block}; ({ escHtml, safeIcon, safeColor, iconSvg, buildSections })`, {});
const j = (x) => JSON.parse(JSON.stringify(x));
const KNOWN = [
  { id: "working", pivot: "Working", chip: "Working", icon: '<path d="M13 3z"/>' },
  { id: "todo", pivot: "To-do", chip: "To-do", icon: '<circle cx="12" cy="12" r="9"/>' },
];
const sec = (id, o) => Object.assign({ id, label: id, icon: '<path d="M1 1h4"/>', color: "#336699", order: 1, archived: 0 }, o);
const act = (section) => ({ status: "active", section });
const ids = (a) => a.map((d) => d.id);

test("a new hub section renders with its icon and color", () => {
  const defs = f.buildSections([sec("todo", { order: 1 }), sec("fresh", { label: "Fresh", icon: '<path d="M2 2l5 5"/><circle cx="12" cy="12" r="3"/>', color: "#aa3366", order: 2 })], [act("fresh")], KNOWN);
  assert.deepStrictEqual(ids(defs), ["todo", "fresh"]);
  const d = defs[1];
  assert.strictEqual(d.pivot, "Fresh");
  const svg = f.iconSvg(d);
  assert.strictEqual(svg, '<svg viewBox="0 0 24 24" style="--sc:#aa3366"><path d="M2 2l5 5"/><circle cx="12" cy="12" r="3"/></svg>');
});

test("KNOWN is used only when the hub list is empty", () => {
  for (const hub of [[], null, undefined, "x", [null, { id: "" }]]) {
    const defs = f.buildSections(hub, [act("todo")], KNOWN);
    assert.deepStrictEqual(ids(defs), ["working", "todo"]);
  }
  const defs = f.buildSections([sec("fresh")], [act("todo")], KNOWN);
  assert.deepStrictEqual(ids(defs).includes("working"), false);
  // an id on a task but missing from the hub list gets a generic tab, not a KNOWN icon
  assert.strictEqual(defs.find((d) => d.id === "todo").icon, '<circle cx="12" cy="12" r="9"/>');
  assert.strictEqual(defs.find((d) => d.id === "todo").color, null);
});

test("hub order wins: order, then id", () => {
  const defs = f.buildSections([sec("b", { order: 2 }), sec("a", { order: 2 }), sec("z", { order: 1 })], [], KNOWN);
  assert.deepStrictEqual(ids(defs), ["z", "a", "b"]);
});

test("archived sections show only while an active task uses them, with archived:true", () => {
  const hub = [sec("todo"), sec("old", { archived: 1, order: 2 })];
  assert.deepStrictEqual(ids(f.buildSections(hub, [act("todo")], KNOWN)), ["todo"]);
  const defs = f.buildSections(hub, [act("todo"), act("old"), { status: "done", section: "old" }], KNOWN);
  assert.deepStrictEqual(j(defs.map((d) => [d.id, d.archived])), [["todo", false], ["old", true]]);
  assert.deepStrictEqual(ids(f.buildSections(hub, [{ status: "done", section: "old" }], KNOWN)), ["todo"]);
  assert.strictEqual(f.buildSections([sec("old", { archived: true })], [], KNOWN)[0].archived, true); // never empty
});

test("icon markup: allowed shapes pass, a bare path string becomes a path", () => {
  assert.strictEqual(f.safeIcon('<path d="M4 7h16M5 7v12"/><circle cx="12" cy="12" r="9"/>'), '<path d="M4 7h16M5 7v12"/><circle cx="12" cy="12" r="9"/>');
  assert.strictEqual(f.safeIcon("M4 7h16"), '<path d="M4 7h16"/>');
  assert.strictEqual(f.safeIcon('<rect x="4" y="4" width="6" height="16" rx="1.5"></rect>'), "");
});

test("icon markup: scripts, handlers, other tags and odd attributes are refused", () => {
  const bad = [
    '<script>alert(1)</script>',
    '<path d="M1 1" onload="alert(1)"/>',
    '<path d="M1 1"/><img src=x onerror=alert(1)>',
    '<svg onload="alert(1)"></svg>',
    '<path d="M1 1" style="x"/>',
    '<path d="M1 1"/>"><script>',
    '<circle cx="1&quot;" cy="1" r="1"/>',
    '<path d="<b>"/>',
    '<path d="M1 1" d="M2 2"/>',
    '<animate onbegin="alert(1)"/>',
    '<path d=\'M1 1\'/>',
  ];
  for (const b of bad) assert.strictEqual(f.safeIcon(b), "", b);
  // a refused icon falls back to the generic circle inside buildSections
  const d = f.buildSections([sec("x", { icon: '<script>alert(1)</script>' })], [], KNOWN)[0];
  assert.strictEqual(d.icon, '<circle cx="12" cy="12" r="9"/>');
  assert.strictEqual(d.icon.includes("script"), false);
});

test("color: only hex reaches the style attribute", () => {
  assert.strictEqual(f.safeColor("#6750A4"), "#6750A4");
  assert.strictEqual(f.safeColor("#fff"), "#fff");
  for (const c of ['red', '#12', 'url(x)', '#123456;x:y', '"><b>', null, 5]) assert.strictEqual(f.safeColor(c), null, String(c));
  const d = f.buildSections([sec("x", { color: 'red;" onload="x' })], [], KNOWN)[0];
  assert.strictEqual(f.iconSvg(d), '<svg viewBox="0 0 24 24"><path d="M1 1h4"/></svg>');
});

test("labels and ids are data: kept raw in defs, escaped by escHtml at render", () => {
  const d = f.buildSections([sec("x", { label: '<img src=x onerror=alert(1)>"' })], [], KNOWN)[0];
  assert.strictEqual(d.pivot, '<img src=x onerror=alert(1)>"');
  assert.strictEqual(f.escHtml(d.pivot), "&lt;img src=x onerror=alert(1)&gt;&quot;");
  assert.strictEqual(f.escHtml(`a&b<c>"d'e`), "a&amp;b&lt;c&gt;&quot;d&#39;e");
  // a label that is not a string falls back to the id
  assert.strictEqual(f.buildSections([sec("fallback", { label: 5 })], [], KNOWN)[0].pivot, "Fallback");
});

test("app.js renders every def field through esc or iconSvg", () => {
  assert.ok(src.includes("const esc = escHtml;"));
  assert.ok(!/\$\{[A-Za-z.\[\]]*\.(icon)\}/.test(src.replace(/\$\{def\.icon\}/, "")), "raw .icon outside iconSvg");
  assert.ok(!/>\$\{s\.chip\}</.test(src), "chip must be escaped");
});

test("app.css styles .secrow .sw2 svg as stroke icon", () => {
  const css = fs.readFileSync(path.join(__dirname, "../app/src/main/assets/app.css"), "utf8");
  const m = css.match(/\.secrow \.sw2 svg\s*\{([^}]+)\}/);
  assert.ok(m, "missing .secrow .sw2 svg rule");
  assert.ok(m[1].includes("fill: none"), "missing fill: none on .secrow .sw2 svg");
  assert.ok(m[1].includes("stroke: var(--sc, currentColor)"), "missing stroke: var(--sc, currentColor) on .secrow .sw2 svg");
});
