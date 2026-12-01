const fs = require("fs"), vm = require("vm"), assert = require("assert");
const m = fs.readFileSync(process.argv[2], "utf8").match(/\/\/ <preset-slot>([\s\S]*?)\/\/ <\/preset-slot>/);
assert(m, "preset-slot markers not found");
const ctx = {}; vm.createContext(ctx); vm.runInContext(m[1] + "\nthis.presetSlot = presetSlot;", ctx);
const slots = [{ id: 1, has_filament: true }, { id: 2, has_filament: true }, { id: 3, has_filament: false }, { id: 4, has_filament: true }];
const p = ctx.presetSlot;
assert.strictEqual(p({ tool_id: 0 }, slots, { 0: 2, 1: 1 }), 2);              // used slot 2 last time and it still holds filament
assert.strictEqual(p({ tool_id: 1 }, slots, { "0": 2, "1": 1 }), 1);          // JSON keys are strings
assert.strictEqual(p({ tool_id: 0 }, slots, { 0: 3 }), null);                  // that slot is empty now: fall back
assert.strictEqual(p({ tool_id: 0 }, slots, { 0: 9 }), null);                  // a slot that does not exist
assert.strictEqual(p({ tool_id: 2 }, slots, { 0: 2 }), null);                  // this colour was not in the old mapping
assert.strictEqual(p({ tool_id: 0 }, slots, null), null);
assert.strictEqual(p({ tool_id: 0 }, slots, undefined), null);
assert.strictEqual(p({ tool_id: 0 }, [], { 0: 1 }), null);
console.log("preset slot ok");
