// Runs the page's picture-retry rule (between the <thumb-retry> markers in app.js).
const fs = require("fs"), vm = require("vm"), assert = require("assert");
const m = fs.readFileSync(process.argv[2], "utf8").match(/\/\/ <thumb-retry>([\s\S]*?)\/\/ <\/thumb-retry>/);
assert(m, "thumb-retry markers not found");
const ctx = {};
vm.createContext(ctx);
vm.runInContext(m[1] + "\nthis.onThumbError = onThumbError;", ctx);
const img = { dataset: {}, style: {}, src: "api/files/thumb?name=a" };
const scheduled = [];
const later = (fn, ms) => scheduled.push([fn, ms]);

ctx.onThumbError(img, "api/files/thumb?name=a", later);                         // first failure: wait, then try again
assert.strictEqual(img.style.visibility, undefined, "must stay visible while it will be retried");
assert.strictEqual(scheduled.length, 1);
assert(scheduled[0][1] >= 1000, "the retry must wait a while, not hammer the printer");
assert.strictEqual(img.src, "api/files/thumb?name=a", "nothing changes until the wait is over");
scheduled[0][0]();
assert.strictEqual(img.src, "api/files/thumb?name=a&retry=1");

ctx.onThumbError(img, "api/files/thumb?name=a", later);                         // second failure: give up quietly
assert.strictEqual(img.style.visibility, "hidden");
assert.strictEqual(scheduled.length, 1, "no endless retries");
ctx.onThumbError(img, "api/files/thumb?name=a", later);
assert.strictEqual(scheduled.length, 1);
console.log("retry logic ok");
