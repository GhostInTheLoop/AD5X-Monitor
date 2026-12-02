const fs = require("fs"), vm = require("vm"), assert = require("assert");
const m = fs.readFileSync(process.argv[2], "utf8").match(/\/\/ <shortfall>([\s\S]*?)\/\/ <\/shortfall>/);
assert(m, "shortfall markers not found");
const ctx = {}; vm.createContext(ctx); vm.runInContext(m[1] + "\nthis.shortfalls = shortfalls;", ctx);
const f = ctx.shortfalls;
const spools = [{ slot: 1, remaining_g: 100 }, { slot: 2, remaining_g: 60 }, { slot: 3, remaining_g: 5, archived: true }, { slot: 4, remaining_g: 0 }];
assert.strictEqual(f([{ label: "C1", grams: 40, slot: 1 }], spools).length, 0);                       // fits
assert.strictEqual(f([{ label: "C1", grams: 100, slot: 1 }], spools).length, 0);                      // exactly enough is enough
const one = f([{ label: "C1", grams: 80, slot: 2 }], spools);
assert.strictEqual(one.length, 1); assert.strictEqual(one[0].slot, 2); assert.strictEqual(one[0].need, 80); assert.strictEqual(one[0].have, 60);
const two = f([{ label: "C1", grams: 40, slot: 2 }, { label: "C2", grams: 40, slot: 2 }], spools);   // each fits alone, together they do not
assert.strictEqual(two.length, 1); assert.strictEqual(two[0].need, 80); assert.deepStrictEqual(Array.from(two[0].labels), ["C1", "C2"]);
assert.strictEqual(f([{ label: "C1", grams: 40, slot: 1 }, { label: "C2", grams: 40, slot: 2 }], spools).length, 0);   // different slots: separate
assert.strictEqual(f([{ label: "C1", grams: 50, slot: 3 }], spools).length, 0);                       // archived spool is not "the spool in that slot"
assert.strictEqual(f([{ label: "C1", grams: 50, slot: 9 }], spools).length, 0);                       // no spool known: nothing to compare (the line says so)
assert.strictEqual(f([{ label: "C1", grams: 1, slot: 4 }], spools).length, 1);                        // an empty spool is short
assert.strictEqual(f([{ label: "C1", grams: 0, slot: 4 }, { label: "C2", grams: null, slot: 4 }], spools).length, 0);   // unknown weight: no claim
assert.strictEqual(f([{ label: "C1", grams: 50, slot: NaN }], spools).length, 0);
assert.strictEqual(f([], spools).length, 0); assert.strictEqual(f([{ label: "C1", grams: 5, slot: 1 }], null).length, 0);
console.log("shortfall ok");
