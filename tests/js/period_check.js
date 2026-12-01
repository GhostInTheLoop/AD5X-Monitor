const fs = require("fs"), vm = require("vm"), assert = require("assert");
const m = fs.readFileSync(process.argv[2], "utf8").match(/\/\/ <period-summary>([\s\S]*?)\/\/ <\/period-summary>/);
assert(m, "period-summary markers not found");
const ctx = {}; vm.createContext(ctx); vm.runInContext(m[1] + "\nthis.periodLine = periodLine;", ctx);
const money = (v) => `£${v.toFixed(2)}`;
const L = ctx.periodLine;
assert.strictEqual(L("Last 7 days", { count: 5, finished: 4, hours: 12.4, filament_g: 210, cost: 4.1 }, money), "Last 7 days: 5 prints (4 finished) · 12.4 h · 210 g · £4.10");
assert.strictEqual(L("Last 7 days", { count: 1, finished: 1, hours: 1, filament_g: 5, cost: 0 }, money), "Last 7 days: 1 print (1 finished) · 1 h · 5 g");   // singular, no cost when there is none
assert.strictEqual(L("x", { count: 0, finished: 0, hours: 0, filament_g: 0, cost: 0 }, money), "");                                      // an empty period shows nothing
assert.strictEqual(L("x", null, money), "");
assert.strictEqual(L("x", undefined, money), "");
console.log("period lines ok");
