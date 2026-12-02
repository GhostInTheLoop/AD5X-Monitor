const fs = require("fs"), vm = require("vm"), assert = require("assert");
const m = fs.readFileSync(process.argv[2], "utf8").match(/\/\/ <livestream>([\s\S]*?)\/\/ <\/livestream>/);
assert(m, "livestream markers not found");
const ctx = { Uint8Array, Error, Number, String, RegExp }; vm.createContext(ctx);
vm.runInContext(m[1] + "\nthis.cut = livePictures; this.MAX = LIVE_MAX_FRAME;", ctx);
const enc = (s) => Uint8Array.from(Buffer.from(s, "latin1"));
const jpeg = (n, size = 50) => { const b = new Uint8Array(size); b[0] = 0xff; b[1] = 0xd8; b.fill(n, 2, size - 2); b[size - 2] = 0xff; b[size - 1] = 0xd9; return b; };
const part = (j, head = "--ffdashframe\r\nContent-Type: image/jpeg\r\nContent-Length: " + j.length + "\r\n\r\n") => Buffer.concat([Buffer.from(head, "latin1"), Buffer.from(j), Buffer.from("\r\n")]);
const U = (b) => new Uint8Array(b);
const cut = (b) => { const r = ctx.cut(b); return { frames: r.frames.map((f) => Array.from(f)), rest: Array.from(r.rest) }; };
const eq = (a, b) => assert.strictEqual(JSON.stringify(a), JSON.stringify(b));
// whole pictures
let r = cut(U(Buffer.concat([part(jpeg(1)), part(jpeg(2))])));
eq(r.frames, [Array.from(jpeg(1)), Array.from(jpeg(2))]); eq(r.rest, []);
// a picture that has not all arrived: nothing yet, and what came is kept for the next piece
const full = part(jpeg(3, 400)), half = full.subarray(0, 200);
r = cut(U(half)); eq(r.frames, []); eq(r.rest, Array.from(half));
r = cut(U(Buffer.concat([part(jpeg(4)), full.subarray(0, 120)]))); eq(r.frames.length, 1); eq(r.rest, Array.from(full.subarray(0, 120)));
// only a part of the header so far
r = cut(U(Buffer.from("--ffdashframe\r\nContent-Ty", "latin1"))); eq(r.frames, []); eq(r.rest.length, 25);
r = cut(U(Buffer.alloc(0))); eq(r.frames, []); eq(r.rest, []);
// header forms: other header lines, any case, spaces, and a line break before the boundary
eq(cut(U(part(jpeg(5), "--x\r\ncontent-length:   50  \r\n\r\n"))).frames.length, 1);
eq(cut(U(part(jpeg(5), "--x\r\nX-Other: 1\r\nContent-Type: image/jpeg\r\nCONTENT-LENGTH: 50\r\nX-Last: 2\r\n\r\n"))).frames.length, 1);
eq(cut(U(Buffer.concat([Buffer.from("\r\n\r\n"), part(jpeg(6))]))).frames.length, 1);
// a picture that happens to contain a blank line inside its own bytes is not cut short
const tricky = jpeg(7, 80); tricky.set([13, 10, 13, 10], 30);
r = cut(U(part(tricky))); eq(r.frames.length, 1); eq(r.frames[0], Array.from(tricky));
// the pictures are copies, not views of the received buffer
const src = U(part(jpeg(8))); r = ctx.cut(src); src.fill(0); eq(Array.from(r.frames[0]), Array.from(jpeg(8)));
// things that are not our stream are refused, not guessed at
const bad = (b, why) => assert.throws(() => ctx.cut(b), /not a camera part|bad picture size|no end of the part header/, why);
bad(U(part(jpeg(1), "HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\n")), "no boundary line");
bad(U(part(jpeg(1), "--x\r\nContent-Type: image/jpeg\r\n\r\n")), "no length");
bad(U(part(jpeg(1), "--x\r\nContent-Length: 0\r\n\r\n")), "empty picture");
bad(U(part(jpeg(1), "--x\r\nContent-Length: " + (ctx.MAX + 1) + "\r\n\r\n")), "too big");
bad(U(part(jpeg(1), "--x\r\nContent-Length: 99999999999999999999\r\n\r\n")), "absurd");
bad(U(part(jpeg(1), "--x\r\nContent-Length: abc\r\n\r\n")), "not a number");
bad(U(Buffer.alloc(3000, 65)), "endless junk with no blank line");
bad(U(Buffer.from("<html>" + "x".repeat(3000), "latin1")), "an html page");
eq(ctx.cut(U(part(jpeg(9), "--x\r\nContent-Length: " + ctx.MAX + "\r\n\r\n").subarray(0, 60))).frames.length, 0);      // the largest allowed size is allowed
console.log("live parser ok");
