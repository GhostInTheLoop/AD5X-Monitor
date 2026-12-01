// Runs the page's cost-estimate functions (between the <cost-estimate> markers in app.js) against many cases.
const fs = require("fs"), vm = require("vm"), assert = require("assert");
const src = fs.readFileSync(process.argv[2], "utf8");
const m = src.match(/\/\/ <cost-estimate>([\s\S]*?)\/\/ <\/cost-estimate>/);
assert(m, "cost-estimate markers not found");
const ctx = { state: { spools: [], cfg: { energy: { kwh_price: 0, watts: 0 } } } };
vm.createContext(ctx);
vm.runInContext(m[1] + "\nthis.estimateCost = estimateCost; this.runningCost = runningCost;", ctx);
const est = (f, spools, energy) => { ctx.state.spools = spools; ctx.state.cfg = { energy: energy || { kwh_price: 0, watts: 0 } }; return ctx.estimateCost(f); };
const near = (a, b) => assert(a !== null && Math.abs(a - b) < 1e-9, `${a} !== ${b}`);
const sp = (slot, material, price, initial, extra) => ({ slot, material, price, initial_g: initial, archived: false, ...extra });
const two = { print_time_s: 3600, tools: [{ slot_id: 1, material: "PLA", weight_g: 12.5 }, { slot_id: 2, material: "PLA", weight_g: 9 }] };

// each colour uses the spool in its slot: 12.5 g x 20/1000 + 9 g x 30/1000
near(est(two, [sp(1, "PLA", 20, 1000), sp(2, "PLA", 30, 1000)]), 0.25 + 0.27);
// a colour whose slot has no priced spool falls back to the average price of priced spools of the same material
near(est(two, [sp(1, "PLA", 20, 1000), sp(null, "PLA", 40, 1000)]), 12.5 * 0.02 + 9 * ((0.02 + 0.04) / 2));
// ...but never from another material
assert.strictEqual(est({ tools: [{ slot_id: 3, material: "PETG", weight_g: 10 }] }, [sp(1, "PLA", 20, 1000)]), null);
near(est({ tools: [{ slot_id: 3, material: "PETG", weight_g: 10 }] }, [sp(1, "PLA", 20, 1000), sp(null, "PETG", 40, 1000)]), 0.4);
// the second PLA colour has no spool of its own but another PLA spool is priced, so that price is used
near(est(two, [sp(1, "PLA", 20, 1000)]), (12.5 + 9) * 0.02);
// no priced spool of the right material for a colour: no figure at all, not a partial one
const mixed = { tools: [{ slot_id: 1, material: "PLA", weight_g: 10 }, { slot_id: 2, material: "PETG", weight_g: 10 }] };
assert.strictEqual(est(mixed, [sp(1, "PLA", 20, 1000)]), null);
assert.strictEqual(est(two, []), null);
assert.strictEqual(est(two, [sp(1, "PLA", 0, 1000), sp(2, "PLA", 0, 1000)]), null);        // price 0 = unknown
assert.strictEqual(est(two, [sp(1, "PLA", 20, 0), sp(2, "PLA", 30, 0)]), null);            // no division by a zero spool weight
// archived spools are ignored, both for the slot and for the material average
assert.strictEqual(est(two, [sp(1, "PLA", 20, 1000, { archived: true }), sp(2, "PLA", 30, 1000, { archived: true })]), null);
// files without per-colour data (single colour, or not listed) give nothing
assert.strictEqual(est({ print_time_s: 60, tools: [] }, [sp(1, "PLA", 20, 1000)]), null);
assert.strictEqual(est({ print_time_s: 60 }, [sp(1, "PLA", 20, 1000)]), null);
assert.strictEqual(est({ tools: [{ slot_id: 1, material: "PLA", weight_g: 0 }] }, [sp(1, "PLA", 20, 1000)]), null);
// material comparison ignores case
near(est({ tools: [{ slot_id: 4, material: "pla", weight_g: 100 }] }, [sp(null, "PLA", 25, 1000)]), 2.5);
// electricity is added only when both the price and the power are set: 2 h x 0.15 kW x 0.5
const long = { print_time_s: 7200, tools: [{ slot_id: 1, material: "PLA", weight_g: 100 }] };
near(est(long, [sp(1, "PLA", 20, 1000)], { kwh_price: 0.5, watts: 150 }), 2 + 0.15);
near(est(long, [sp(1, "PLA", 20, 1000)], { kwh_price: 0, watts: 150 }), 2);
near(est(long, [sp(1, "PLA", 20, 1000)], { kwh_price: 0.5, watts: 0 }), 2);
near(est({ tools: long.tools }, [sp(1, "PLA", 20, 1000)], { kwh_price: 0.5, watts: 150 }), 2);   // unknown time: no electricity

// the print that is running now: uses the slots chosen at the start (plan_slots), else the file's own slots
const file = { name: "a.3mf", print_time_s: 3600, tools: [{ tool_id: 0, slot_id: 1, material: "PLA", weight_g: 100 }, { tool_id: 1, slot_id: 2, material: "PLA", weight_g: 50 }] };
const run = (st, files, spools) => { ctx.state.files = files; ctx.state.spools = spools; ctx.state.cfg = { energy: { kwh_price: 0, watts: 0 } }; return ctx.runningCost(st); };
const spools = [sp(1, "PLA", 10, 1000), sp(2, "PLA", 40, 1000)];
near(run({ state: "printing", file: "a.3mf" }, [file], spools), 100 * 0.01 + 50 * 0.04);                            // the file's own slots: 1.0 + 2.0
near(run({ state: "printing", file: "a.3mf", plan_slots: { 0: 2, 1: 1 } }, [file], spools), 100 * 0.04 + 50 * 0.01);   // swapped at the start: 4.0 + 0.5
near(run({ state: "printing", file: "a.3mf", plan_slots: { "0": 2 } }, [file], spools), 100 * 0.04 + 50 * 0.04);      // only colour 0 was changed
assert.strictEqual(run({ state: "printing", file: "other.3mf" }, [file], spools), null);                             // not in the printer's list
assert.strictEqual(run({ state: "printing", file: "a.3mf" }, [], spools), null);
assert.strictEqual(run({ state: "printing", file: "a.3mf" }, [file], []), null);                                     // no priced spools
for (const state of ["ready", "completed", "cancelled", "error", "unknown", undefined]) assert.strictEqual(run({ state, file: "a.3mf" }, [file], spools), null, String(state));   // nothing running: no cost
for (const state of ["heating", "calibrating", "printing", "paused", "pausing"]) assert.notStrictEqual(run({ state, file: "a.3mf" }, [file], spools), null, state);
console.log("file cost estimate: all cases ok");
