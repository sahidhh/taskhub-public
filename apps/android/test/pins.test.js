"use strict";
// Pure pin/pane helpers from app.js (between the pure markers); no DOM, no deps. Run: node --test test/
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const src = fs.readFileSync(path.join(__dirname, "..", "app", "src", "main", "assets", "app.js"), "utf8");
const block = src.slice(src.indexOf("/* pure:start */"), src.indexOf("/* pure:end */"));
const f = vm.runInNewContext(`${block}; ({ liveIds, liveCols, paneAfter })`, {});
const j = (x) => JSON.parse(JSON.stringify(x));
const defs = ["working", "pending", "todo", "enhancement", "idea", "backlog", "x"].map((id) => ({ id }));
const ids = (a) => a.map((c) => c.id);
const act = (section) => ({ status: "active", section });

test("liveIds counts only active tasks with a section", () => {
  const s = f.liveIds([act("todo"), act("todo"), { status: "done", section: "idea" }, { status: "active" }], (t) => t.section);
  assert.deepStrictEqual([...s], ["todo"]);
});

test("liveCols keeps defs order, drops empty, falls back to the first def", () => {
  assert.deepStrictEqual(ids(f.liveCols(defs, new Set(["idea", "working"]))), ["working", "idea"]);
  assert.deepStrictEqual(ids(f.liveCols(defs, new Set())), ["working"]);
});

test("paneAfter: by id, else the neighbour clamped", () => {
  const c = defs.slice(0, 4);
  assert.strictEqual(f.paneAfter("todo", 0, c), 2);
  assert.strictEqual(f.paneAfter("gone", 3, c), 3);
  assert.strictEqual(f.paneAfter("gone", 9, c), 3);
  assert.strictEqual(f.paneAfter(undefined, 1, c), 1);
  assert.strictEqual(f.paneAfter(null, undefined, c), 0);
});
