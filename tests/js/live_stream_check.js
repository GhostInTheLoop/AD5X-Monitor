// Feeds the bytes of a real camera stream (made by the server) to the page's picture cutter in odd-sized pieces, the way a network does.
const fs = require("fs"), vm = require("vm"), assert = require("assert"), crypto = require("crypto");
const m = fs.readFileSync(process.argv[2], "utf8").match(/\/\/ <livestream>([\s\S]*?)\/\/ <\/livestream>/);
assert(m, "livestream markers not found");
const ctx = { Uint8Array, Error, Number, String, RegExp }; vm.createContext(ctx);
vm.runInContext(m[1] + "\nthis.cut = livePictures;", ctx);
const bytes = new Uint8Array(fs.readFileSync(process.argv[3]));
const expected = JSON.parse(fs.readFileSync(process.argv[4], "utf8"));                      // sha256 of every picture the server put in the stream
const sha = (u8) => crypto.createHash("sha256").update(Buffer.from(u8)).digest("hex");
const join = (a, b) => { const j = new Uint8Array(a.length + b.length); j.set(a); j.set(b, a.length); return j; };
function play(sizeOf) {                                                                       // what startLive() does with each piece that arrives
  let buf = new Uint8Array(0), got = [], at = 0, i = 0;
  while (at < bytes.length) {
    const n = Math.min(sizeOf(i++), bytes.length - at);
    const r = ctx.cut(join(buf, bytes.subarray(at, at + n)));
    got.push(...r.frames.map(sha)); buf = r.rest; at += n;
  }
  assert.strictEqual(buf.length, 0, "bytes left over at the end");
  return got;
}
let seed = 12345; const rnd = () => (seed = (seed * 1103515245 + 12345) & 0x7fffffff) / 0x7fffffff;
for (const [name, f] of [["one piece", () => bytes.length], ["1 byte at a time", () => 1], ["7 bytes", () => 7], ["4096 bytes", () => 4096],
                         ["random 1 to 5000", () => 1 + Math.floor(rnd() * 5000)], ["random 1 to 40", () => 1 + Math.floor(rnd() * 40)]]) {
  assert.deepStrictEqual(play(f), expected, name);
}
console.log(`live stream ok (${expected.length} pictures)`);
