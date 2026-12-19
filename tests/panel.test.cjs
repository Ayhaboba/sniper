// Optional offline render checks with Node.js >= 18. No browser or network required.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const html = fs.readFileSync(path.join(__dirname, "../sniper/index.html"), "utf8");
const js = html.split("<script>")[1].split("</script>")[0];
const fields = new Map();
for (const [, name] of html.matchAll(/ id="([\w-]+)"/g)) {
  fields.set(name, { value: "", style: {}, clientWidth: 700, clientHeight: 221 });
}
const byId = id => fields.get(id);
const document = { getElementById: byId, addEventListener() {}, querySelectorAll: () => [] };
const sandbox = { document, window: { addEventListener() {} }, fetch: () => new Promise(() => {}) };
vm.createContext(sandbox);
vm.runInContext(js, sandbox);
const token = { mint: "123456789", symbol: '<img onerror="bad">', flow: 500000000,
  buyers: 5, start: 0, state: "open", opened: 1000, pnl: null, cost: 50010000 };
const state = { ms: 5000, stats: { wins: 1, sell: 1 }, feed: {}, status: "finished", done: true,
  mode: "replay", source: "live", positions: [token], config: { balance: 1e9 }, cash: 1e9,
  reserved: 1e8, realized: -1000, fees: 100, equity: null, unknown: 1,
  closed: [{...token, pnl: -1000, pct: -0.1, hold_ms: 1000, reason: "stop"}],
  curve: [[0,0],[5000,-1000]], actions: [], watch: [] };
sandbox.input = state;
test("negative PnL, unknown price and escaped market data", () => {
  vm.runInContext("state=input;render(state)", sandbox);
  assert.match(byId("cash").innerHTML, /0\.90000/);
  assert.equal(byId("pnl").className, "big down");
  assert.match(byId("equity").innerHTML, /—/);
  assert.equal(byId("warning").hidden, false);
  assert.doesNotMatch(byId("plot").innerHTML, /NaN|Infinity/);
  assert.match(byId("feed").innerHTML, /&lt;img/);
  assert.doesNotMatch(byId("table").innerHTML, /<img/);
  vm.runInContext('selectTab("positions")', sandbox);
  assert.match(byId("table").innerHTML, /Нет цены/);
  byId("filter").value = "no-such-symbol";
  byId("filter").oninput();
  assert.match(byId("table").innerHTML, /Совпадений нет/);
});
test("empty and flat charts", () => {
  for (const curve of [[[0,0]], [[0,0],[0,0]]]) {
    sandbox.input = {...state, ms: 0, curve, realized: 0, stats: {}, positions: [], unknown: 0};
    vm.runInContext("state=input;render(state)", sandbox);
    assert.doesNotMatch(byId("plot").innerHTML, /NaN|Infinity/);
    assert.equal(byId("warning").hidden, true);
  }
});
