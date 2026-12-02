const fs = require("fs"), vm = require("vm"), assert = require("assert");
const m = fs.readFileSync(process.argv[2], "utf8").match(/\/\/ <queue>([\s\S]*?)\/\/ <\/queue>/);
assert(m, "queue markers not found");
const ctx = { IDLE: ["ready", "completed", "cancelled"] }; vm.createContext(ctx); vm.runInContext(m[1] + "\nthis.line = queueLine; this.btn = queueButton;", ctx);
const l = ctx.line, btn = (q, st) => JSON.parse(JSON.stringify(ctx.btn(q, st)));
assert.strictEqual(l({ leveling: true, mapping: {} }), "Level bed");
assert.strictEqual(l({ leveling: false, mapping: {} }), "No bed levelling");
assert.strictEqual(l({ mapping: {} }), "Level bed");                                            // an entry without the field levels (the default)
assert.strictEqual(l({ leveling: true, mapping: { 0: 2, 1: 3 } }), "Level bed · colour 1 → slot 2, colour 2 → slot 3");
assert.strictEqual(l({ leveling: true, mapping: { "1": 4, "0": 1 } }), "Level bed · colour 1 → slot 1, colour 2 → slot 4");     // in colour order, not key order
assert.strictEqual(l({ leveling: false, mapping: { "0": 2 } }), "No bed levelling · colour 1 → slot 2");
assert.strictEqual(l({ leveling: true }), "Level bed"); assert.strictEqual(l({ leveling: true, mapping: null }), "Level bed");
assert.strictEqual(l({ leveling: true, mapping: { x: 2, 1: "y", 2: 3.5 } }), "Level bed");     // junk entries are ignored, never shown as NaN
const q = [{ file: "cube.gcode" }, { file: "b.gcode" }];
assert.deepStrictEqual(btn(q, { state: "ready" }), { disabled: false, label: "Start next: cube.gcode", note: "" });
for (const idle of ["ready", "completed", "cancelled"]) assert.strictEqual(btn(q, { state: idle }).disabled, false, idle);        // free: can start
for (const busy of ["printing", "paused", "heating", "pausing", "calibrating", "error", "unknown", "busy"]) {
  const b = btn(q, { state: busy });
  assert.strictEqual(b.disabled, true, busy); assert.strictEqual(b.note, "The printer is busy; the next file can be started when it is free.", busy);
}
assert.strictEqual(btn(q, null).disabled, true); assert.strictEqual(btn(q, undefined).disabled, true);                         // no status yet: not pressable
assert.deepStrictEqual(btn([], { state: "ready" }), { disabled: true, label: "Start next", note: "" });                         // nothing waiting: no note either
assert.deepStrictEqual(btn(null, { state: "printing" }), { disabled: true, label: "Start next", note: "" });
const long = btn([{ file: "a-very-long-file-name-for-a-vase-with-many-parts.gcode" }], { state: "ready" }).label;
assert.strictEqual(long, "Start next: a-very-long-file-name-for-a…");                                                            // shortened to 27 characters plus an ellipsis
assert.strictEqual(btn([{ file: "x".repeat(28) }], { state: "ready" }).label, "Start next: " + "x".repeat(28));                 // exactly 28 fits
console.log("queue ok");
