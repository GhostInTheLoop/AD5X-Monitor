const fs = require("fs"), vm = require("vm"), assert = require("assert");
const m = fs.readFileSync(process.argv[2], "utf8").match(/\/\/ <trace>([\s\S]*?)\/\/ <\/trace>/);
assert(m, "trace markers not found");
const ctx = {}; vm.createContext(ctx); vm.runInContext(m[1] + "\nthis.points = tracePoints; this.label = traceLabel;", ctx);
const j = (v) => JSON.parse(JSON.stringify(v));
assert.deepStrictEqual(j(ctx.points([[100, 25, 0, 24, 0], [130, 200, 215, 60, 60]])),
  [{ t: 100, nozzle: 25, nozzle_target: null, bed: 24, bed_target: null }, { t: 130, nozzle: 200, nozzle_target: 215, bed: 60, bed_target: 60 }]);   // a target of 0 means "off": no dashed line
assert.deepStrictEqual(j(ctx.points([[1, 2, 3], "x", null, [1, 2, 3, 4, 5, 6], [10, 20, 30, 40, 50]])).length, 1);                                   // malformed samples are dropped
assert.deepStrictEqual(j(ctx.points(null)), []); assert.deepStrictEqual(j(ctx.points({})), []); assert.deepStrictEqual(j(ctx.points(undefined)), []);
assert.strictEqual(ctx.label(45), "whole print, 45 s"); assert.strictEqual(ctx.label(119), "whole print, 119 s");
assert.strictEqual(ctx.label(120), "whole print, 2 min"); assert.strictEqual(ctx.label(5400), "whole print, 90 min");
console.log("trace ok");
