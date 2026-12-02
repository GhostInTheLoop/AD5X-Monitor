const fs = require("fs"), vm = require("vm"), assert = require("assert");
const m = fs.readFileSync(process.argv[2], "utf8").match(/\/\/ <ring>([\s\S]*?)\/\/ <\/ring>/);
assert(m, "ring markers not found");
const ctx = {}; vm.createContext(ctx); vm.runInContext(m[1] + "\nthis.ring = ringPercent; this.spool = spoolPercent;", ctx);
const { ring } = ctx;
const spool = (v) => { const r = ctx.spool(v); return r === null ? null : Math.round(r * 1e6) / 1e6; };       // ignore floating-point noise in the last digits
assert.strictEqual(ring({ progress: 77.9, state: "printing" }, true), 77.9);
assert.strictEqual(ring({ progress: 100, state: "completed" }, false), 100);              // a finished print shows a full ring
assert.strictEqual(ring({ progress: 40, state: "ready" }, false), 0);                      // idle: empty, whatever the last number was
assert.strictEqual(ring({ progress: 40, state: "cancelled" }, false), 0);
assert.strictEqual(ring({ progress: 150, state: "printing" }, true), 100);                 // never beyond the ring
assert.strictEqual(ring({ progress: -5, state: "printing" }, true), 0);
for (const bad of [NaN, undefined, null, "x", Infinity]) assert.strictEqual(ring({ progress: bad, state: "printing" }, true), 0, String(bad));
assert.strictEqual(ring({ progress: "62.5", state: "printing" }, true), 62.5);            // a number sent as text still works
assert.strictEqual(ring(null, true), 0); assert.strictEqual(ring(undefined, false), 0);
assert.strictEqual(spool({ initial_g: 1000, remaining_g: 964 }), 96.4);
assert.strictEqual(spool({ initial_g: 1000, remaining_g: 0 }), 0);
assert.strictEqual(spool({ initial_g: 800, remaining_g: 200 }), 25);
assert.strictEqual(spool({ initial_g: 1000, remaining_g: 1200 }), 100);                    // a spool weighed heavier than new: full, not overflowing
assert.strictEqual(spool({ initial_g: 1000, remaining_g: -3 }), 0);
for (const bad of [null, undefined, {}, { initial_g: 0, remaining_g: 5 }, { initial_g: -1, remaining_g: 5 }, { initial_g: 1000 }, { initial_g: 1000, remaining_g: NaN },
                   { initial_g: 1000, remaining_g: "5" }]) assert.strictEqual(spool(bad), null, JSON.stringify(bad));
console.log("ring ok");
