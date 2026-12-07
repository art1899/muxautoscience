// Validate each WebAssembly module the site ships and summarize its structure (sections, what it imports from).
const fs = require("node:fs"), path = require("node:path");
const site = process.argv[2];
const files = ["pyodide/pyodide.asm.wasm", ...fs.readdirSync(path.join(site, "pyodide/wasm")).sort().map((f) => "pyodide/wasm/" + f)];
const NAMES = { 0: "custom", 1: "type", 2: "import", 3: "function", 4: "table", 5: "memory", 6: "global", 7: "export", 8: "start", 9: "element", 10: "code", 11: "data", 12: "datacount", 13: "tag" };
function leb(buf, at) { let r = 0, s = 0, b; do { b = buf[at++]; r += (b & 0x7f) * 2 ** s; s += 7; } while (b & 0x80); return [r, at]; }
for (const f of files) {
  const buf = fs.readFileSync(path.join(site, f));
  const valid = WebAssembly.validate(buf);
  const sections = [], custom = [];
  let at = 8;
  while (at < buf.length) {
    const id = buf[at++]; let size; [size, at] = leb(buf, at);
    if (id === 0) { const [n, a2] = leb(buf, at); custom.push(buf.subarray(a2, a2 + n).toString("utf8")); }
    sections.push(NAMES[id] ?? String(id));
    at += size;
  }
  let imports = "?", exports = "?";
  try {
    const m = new WebAssembly.Module(buf);
    const im = WebAssembly.Module.imports(m), ex = WebAssembly.Module.exports(m);
    const mods = {}; for (const i of im) mods[i.module] = (mods[i.module] || 0) + 1;
    imports = JSON.stringify(mods); exports = ex.length;
  } catch (e) { imports = "compile failed: " + e.message; }
  console.log(`${f}\n   bytes ${buf.length}  valid ${valid}  version ${buf.readUInt32LE(4)}  sections [${[...new Set(sections)].join(", ")}]\n   custom sections [${custom.join(", ")}]\n   imports by module ${imports}  exports ${exports}`);
}
