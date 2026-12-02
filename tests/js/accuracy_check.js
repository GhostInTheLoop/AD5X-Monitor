const fs = require("fs"), vm = require("vm"), assert = require("assert");
const m = fs.readFileSync(process.argv[2], "utf8").match(/\/\/ <accuracy>([\s\S]*?)\/\/ <\/accuracy>/);
assert(m, "accuracy markers not found");
const ctx = {}; vm.createContext(ctx); vm.runInContext(m[1] + "\nthis.line = accuracyLine; this.end = adjustedEnd;", ctx);
const { line, end } = ctx;
assert.strictEqual(line(null), ""); assert.strictEqual(line({ count: 0, ratio: null }), ""); assert.strictEqual(line({ count: 2, ratio: 1.5 }), "");   // too few to mean anything
assert.strictEqual(line({ count: 3, ratio: 1.12 }), "Your prints take about 12% longer than the printer estimates (3 finished prints).");
assert.strictEqual(line({ count: 8, ratio: 0.9 }), "Your prints take about 10% shorter than the printer estimates (8 finished prints).");
assert.strictEqual(line({ count: 8, ratio: 1.02 }), "Prints take about as long as the printer estimates (8 finished prints).");
assert.strictEqual(line({ count: 8, ratio: 0.98 }), "Prints take about as long as the printer estimates (8 finished prints).");
assert.strictEqual(line({ count: 8, ratio: 1.03 }), "Your prints take about 3% longer than the printer estimates (8 finished prints).");   // the first size worth mentioning
assert.strictEqual(line({ count: 3, ratio: 0 }), ""); assert.strictEqual(line({ count: 3, ratio: -1 }), "");
const A = { count: 6, ratio: 1.2 };
assert.strictEqual(end(1000, 3600, A), 1000 + 3600 * 1.2);                                  // 20% longer on an hour left
assert.strictEqual(end(1000, 3600, { count: 6, ratio: 0.8 }), 1000 + 3600 * 0.8);
assert.strictEqual(end(1000, 3600, { count: 4, ratio: 1.2 }), null);                        // under five prints: not trusted for a clock time
assert.strictEqual(end(1000, 20000, { count: 6, ratio: 1.04 }), null);                      // usually right (under 5%): say nothing, even on a long print
assert.strictEqual(end(1000, 20000, { count: 6, ratio: 1.06 }), 1000 + 20000 * 1.06);       // 5% or more and over five minutes: shown
assert.strictEqual(end(1000, 3600, { count: 6, ratio: 1.06 }), null);                       // 6% of an hour is 3.6 minutes: not worth a second time
assert.strictEqual(end(1000, 200, { count: 6, ratio: 1.3 }), null);                         // 60 s difference: not worth a second time
assert.strictEqual(end(1000, 1000, { count: 6, ratio: 1.3 }), 1000 + 1000 * 1.3);           // 300 s difference: shown
assert.strictEqual(end(1000, 0, A), null); assert.strictEqual(end(1000, null, A), null); assert.strictEqual(end(1000, undefined, A), null);
assert.strictEqual(end(1000, 3600, null), null);
console.log("accuracy ok");
