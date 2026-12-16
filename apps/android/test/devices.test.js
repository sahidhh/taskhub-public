"use strict";
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const root = path.join(__dirname, "..", "app", "src", "main", "assets");
const html = fs.readFileSync(path.join(root, "index.html"), "utf8");
const css = fs.readFileSync(path.join(root, "app.css"), "utf8");
const appJs = fs.readFileSync(path.join(root, "app.js"), "utf8");

function makeEl(id) {
  const listeners = {};
  return {
    id,
    hidden: false,
    disabled: false,
    inert: false,
    innerHTML: "",
    focused: false,
    classList: {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      contains(c) { return this._set.has(c); },
    },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    click() { (listeners.click || []).forEach((fn) => fn()); },
    focus() { this.focused = true; },
  };
}

function loadDevicesHarness() {
  const start = appJs.indexOf("/* devices view");
  const end = appJs.indexOf("/* markdown");
  const block = appJs.slice(start, end);

  const ids = [
    "dv-list", "dv-confirm", "dv-offline", "dv-revoke", "dv-close",
    "dv-pair", "dv-no", "dv-yes", "dv-off-cancel", "dv-local",
    "devices", "scrim", "board", "ft", "btn-devices",
  ];
  const els = Object.fromEntries(ids.map((id) => [id, makeEl(id)]));
  els["dv-offline"].hidden = true;
  els["dv-confirm"].hidden = true;

  const calls = { bridge: [], snack: [], readTasks: 0, render: 0, back: 0, push: 0 };
  const windowObj = {};
  const ctx = {
    window: windowObj,
    $: (id) => els[id] || null,
    esc: (s) => String(s),
    fmtDT: (ms) => String(ms),
    bridge: (name) => {
      calls.bridge.push(name);
      if (name === "devices") return;
    },
    snack: (msg, act, err) => calls.snack.push({ msg, act, err }),
    readTasks: () => { calls.readTasks++; },
    render: () => { calls.render++; },
    history: {
      pushState: () => { calls.push++; },
      back: () => { calls.back++; },
    },
    setTimeout: () => {},
    loading: false,
    loadError: false,
    rvOpen: false,
    capOpen: false,
    msheetOpen: false,
    mdlgOpen: false,
  };
  vm.runInNewContext(`${block}`, ctx);
  return { els, calls, window: windowObj, openDevices: ctx.openDevices };
}

test("index.html and app.css include Change hub and offline unpair markup", () => {
  assert.ok(html.includes('id="dv-pair"'));
  assert.ok(html.includes('id="dv-offline"'));
  assert.ok(html.includes('id="dv-off-cancel"'));
  assert.ok(html.includes('id="dv-local"'));
  assert.ok(css.includes("#dv-local"));
  assert.ok(css.includes("#dv-offline"));
});

test("onRevoked offline shows #dv-offline fallback and #dv-local calls unpairLocal", () => {
  const h = loadDevicesHarness();
  h.openDevices();
  assert.strictEqual(h.els["dv-offline"].hidden, true);

  h.window.onRevoked({ ok: false, error: "offline" });
  assert.strictEqual(h.els["dv-offline"].hidden, false);
  assert.strictEqual(h.els["dv-confirm"].hidden, true);
  assert.strictEqual(h.els["dv-revoke"].hidden, false);
  assert.strictEqual(h.els["dv-local"].focused, true);
  assert.strictEqual(h.calls.snack.length, 0);

  h.els["dv-local"].click();
  assert.strictEqual(h.els["dv-local"].disabled, true);
  assert.ok(h.calls.bridge.includes("unpairLocal"));

  h.window.onRevoked({ ok: true, local: true });
  assert.strictEqual(h.els["dv-local"].disabled, false);
  assert.strictEqual(h.els["dv-offline"].hidden, true);
  assert.strictEqual(h.calls.back, 1);
  assert.strictEqual(h.calls.readTasks, 1);
  assert.strictEqual(h.calls.render, 1);
  assert.strictEqual(h.calls.bridge[h.calls.bridge.length - 1], "openPair");
});

test("dv-off-cancel hides #dv-offline and dv-pair opens pairing", () => {
  const h = loadDevicesHarness();
  h.openDevices();
  h.window.onRevoked({ ok: false, error: "offline" });
  assert.strictEqual(h.els["dv-offline"].hidden, false);

  h.els["dv-off-cancel"].click();
  assert.strictEqual(h.els["dv-offline"].hidden, true);
  assert.strictEqual(h.els["dv-revoke"].focused, true);

  h.els["dv-pair"].click();
  assert.strictEqual(h.calls.back, 1);
  assert.ok(h.calls.bridge.includes("openPair"));
});

test("onRevoked non-offline error shows snackbar and keeps #dv-offline hidden", () => {
  const h = loadDevicesHarness();
  h.openDevices();
  h.window.onRevoked({ ok: false, error: "http_500" });
  assert.strictEqual(h.els["dv-offline"].hidden, true);
  assert.strictEqual(h.calls.snack.length, 1);
  assert.strictEqual(h.calls.snack[0].err, true);
});
