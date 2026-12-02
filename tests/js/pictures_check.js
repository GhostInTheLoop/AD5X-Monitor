const fs = require("fs"), vm = require("vm"), assert = require("assert");
const m = fs.readFileSync(process.argv[2], "utf8").match(/\/\/ <pictures>([\s\S]*?)\/\/ <\/pictures>/);
assert(m, "pictures markers not found");
const ctx = {}; vm.createContext(ctx); vm.runInContext(m[1] + "\nthis.cap = pictureCaption;", ctx);
const times = [1000, 1600, 2200, 5800];
assert.strictEqual(ctx.cap(0, times, 1000), "Picture 1 of 4 · 0 min into the print");
assert.strictEqual(ctx.cap(1, times, 1000), "Picture 2 of 4 · 10 min into the print");
assert.strictEqual(ctx.cap(3, times, 1000), "Picture 4 of 4 · 80 min into the print");
assert.strictEqual(ctx.cap(1, times, 1030), "Picture 2 of 4 · 10 min into the print");          // rounds to the nearest minute (9.5 -> 10)
assert.strictEqual(ctx.cap(0, times, 1900), "Picture 1 of 4");                                   // a start after the picture (clocks differ): no negative time
assert.strictEqual(ctx.cap(0, times, undefined), "Picture 1 of 4");
assert.strictEqual(ctx.cap(0, times, null), "Picture 1 of 4"); assert.strictEqual(ctx.cap(0, times, "1000"), "Picture 1 of 4");   // no usable start time: no claim about it
console.log("pictures ok");
