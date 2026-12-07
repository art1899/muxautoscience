// labmux in this page: starts the lab in Pyodide and answers the console's requests inside the page.
//
// This script is not part of labmux.  It is loaded before the console's own
// scripts (app.js, dom.js, sse.js - labmux's page, unchanged but for what
// build.py lists) and stands where a real installation has a server:
//
// * It starts Python (Pyodide v0.29.0) from this page's own files, writes
//   labmux's own files (from python.json) into Pyodide's in-memory file
//   system, and starts the demo bench and labmux's real console application
//   (labmux_browser.start).
// * It replaces window.fetch for requests to /api/...: each one is handed to
//   the console's ASGI application inside the page, with the headers a
//   browser would send from the console's own page; the response streams back
//   chunk by chunk, so the console's event streams are live.  The session
//   cookie is kept here (a browser does not store a cookie from a response
//   made up in the page).  Every other request goes to the real fetch.
// * It is the page's way to Claude: labmux_browser's model backend calls
//   askClaude() with the conversation and gets Claude's reply back (see
//   "Claude" below): inside a Claude viewer, the viewer's own Claude through
//   claude.use("sample"), on the viewer's Claude account.  Anywhere else, and
//   in a view that does not offer Claude, the console runs without the chat.
//
// Nothing here sends anything anywhere except the chat's messages to Claude
// (through the viewer), and nothing is fetched from anywhere but this page's
// own address.
//
// Where Python comes from.  The viewer of a published page lets the page
// fetch only its own files, and serves scripts, JSON, text and WebAssembly
// but no archives.  So Pyodide comes with the page (build.py): its loader,
// main script and WebAssembly module unchanged (pyodide/pyodide.js,
// pyodide.asm.js, pyodide.asm.wasm), and its archives - the standard library
// and the packages labmux needs - as what is in them: their text files in
// pyodide/stdlib.json and pyodide/packages.json, their compiled parts as
// WebAssembly files in pyodide/wasm/.  Pyodide itself still asks for
// "python_stdlib.zip" and "<package>.whl" next to its script; this script
// puts each archive back together (assemble(): an uncompressed zip, byte for
// byte what build.py's assemble() writes - the manifest carries the SHA-256
// to check against) and answers those requests from memory, so that Pyodide
// installs everything with its own code.

(() => {
  "use strict";

  const RUNTIME = "pyodide/"; // Pyodide v0.29.0, this page's own files
  const PACKAGES = ["pydantic", "pyyaml", "jsonschema", "typing-extensions", "starlette", "anyio"];
  // A step that shows no progress for this long says so (the tests set a shorter time).
  const SLOW_MS = Number(window.labmuxPageSlowMs) > 0 ? Number(window.labmuxPageSlowMs) : 45000;
  const HOST = "in-browser.labmux.invalid"; // labmux_browser.ALLOWED_HOST
  const ORIGIN = "http://" + HOST;
  const BENCH = "/home/pyodide/bench";
  const LIB = "/home/pyodide/lib";
  const SAVED_KEY = "labmux-browser-demo.automations";
  const TIER_KEY = "labmux-browser-demo.tier";
  const TIERS = ["quick", "default", "complex"];
  const CLAUDE_WAIT_MS = 12000;
  const encoder = new TextEncoder();
  const realFetch = window.fetch.bind(window);

  // -- storage: a sandboxed frame may have no localStorage, or one that throws -----------------

  function memoryStorage() {
    const kept = new Map();
    return {
      getItem: (key) => (kept.has(String(key)) ? kept.get(String(key)) : null),
      setItem: (key, value) => void kept.set(String(key), String(value)),
      removeItem: (key) => void kept.delete(String(key)),
      clear: () => kept.clear(),
      key: (index) => [...kept.keys()][index] ?? null,
      get length() {
        return kept.size;
      },
    };
  }

  let storage;
  try {
    storage = window.localStorage;
    storage.getItem(TIER_KEY);
  } catch {
    // The console's page reads localStorage (it remembers the operator's name); give it one that
    // forgets on reload instead of letting it fail.
    storage = memoryStorage();
    try {
      Object.defineProperty(window, "localStorage", { value: storage, configurable: true });
    } catch {
      // nothing more can be done; the console then fails to remember the name, which is harmless
    }
  }
  function load(key) {
    try {
      return storage.getItem(key);
    } catch {
      return null;
    }
  }
  function keep(key, value) {
    try {
      storage.setItem(key, value);
    } catch {
      // full or refused: the page works without it
    }
  }

  // -- forms: a sandboxed frame without "allow-forms" fires no submit event ------------------
  //
  // The console's forms (sign-in, the reset of the emergency stop, the chat's Send, Save) act on
  // their submit event and never navigate.  Where the frame blocks form submission, the browser
  // fires no submit event at all; then a press of a submit button, or Enter in a field, is turned
  // into the submit event the console listens for.  Nothing is submitted anywhere.

  function formsBlocked() {
    const probe = document.createElement("form");
    probe.hidden = true;
    let fired = false;
    probe.addEventListener("submit", (event) => {
      fired = true;
      event.preventDefault();
    });
    document.body.append(probe);
    try {
      probe.requestSubmit();
    } catch {
      // treated as blocked
    }
    probe.remove();
    return !fired;
  }

  function submitInstead(form, submitter) {
    form.dispatchEvent(new SubmitEvent("submit", { bubbles: true, cancelable: true, submitter: submitter || null }));
  }

  function shimForms() {
    if (!formsBlocked()) return;
    window.addEventListener(
      "click",
      (event) => {
        const button = event.target instanceof Element ? event.target.closest("button, input[type=submit]") : null;
        if (!button || button.type !== "submit" || !button.form || button.disabled) return;
        event.preventDefault();
        submitInstead(button.form, button);
      },
      true,
    );
    window.addEventListener(
      "keydown",
      (event) => {
        const field = event.target;
        if (event.key !== "Enter" || event.defaultPrevented || event.isComposing) return;
        if (!(field instanceof HTMLInputElement) || !field.form || ["button", "submit", "checkbox", "radio"].includes(field.type)) return;
        event.preventDefault();
        submitInstead(field.form, null);
      },
      false,
    );
  }

  // -- the start overlay ----------------------------------------------------------------------

  const $ = (id) => document.getElementById(id);
  function step(name, state) {
    const item = document.querySelector('#page-boot-steps li[data-step="' + name + '"]');
    if (item) item.dataset.state = state;
  }
  let current = "";
  let currentSince = 0;
  let moved = 0; // when the current step last showed progress
  function begin(name) {
    if (current) step(current, "done");
    current = name;
    currentSince = moved = performance.now();
    step(name, "active");
    slow("");
  }
  function slow(message) {
    const box = $("page-boot-slow");
    if (!box) return;
    box.textContent = message;
    box.hidden = !message;
  }
  function failed(message) {
    if (current) step(current, "failed");
    current = "";
    slow("");
    const box = $("page-boot-error");
    if (box) {
      box.textContent = message;
      box.hidden = false;
    }
    const boot = $("page-boot");
    if (boot) boot.dataset.state = "failed";
  }
  // A step that stands still says so, instead of leaving a silent screen.
  const watch = setInterval(() => {
    if (!current) return;
    const now = performance.now();
    if (now - moved < SLOW_MS) return;
    slow(
      "This step has been running for " +
        Math.round((now - currentSince) / 1000) +
        " s, longer than usual" +
        (current === "download"
          ? ": the connection is slow or has stopped. The page keeps trying; reload it if the numbers stay still."
          : ". If it does not move on, reload the page. If it stops here again, this browser may be short of " +
            "memory or may not allow WebAssembly; a current Chrome, Edge, Firefox or Safari on a computer works."),
    );
  }, 1000);
  function whenDom() {
    return document.readyState === "loading"
      ? new Promise((resolve) => document.addEventListener("DOMContentLoaded", resolve, { once: true }))
      : Promise.resolve();
  }

  // -- the operator token: made here, handed to the console's sign-in like a sign-in link would --

  const tokenBytes = crypto.getRandomValues(new Uint8Array(32));
  const token = btoa(String.fromCharCode(...tokenBytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

  // -- Claude ----------------------------------------------------------------------------------
  //
  // labmux_browser's model backend calls askClaude(requestJson, onText).  The request is {id, turns}:
  // the whole conversation as turns that start and end on a user turn (the first one leads with
  // labmux's instructions and tools).  onText gets the reply's text so far while it streams.  The
  // answer is JSON text: {ok: true, value, tier} or {ok: false, code, message, ...};
  // labmux_browser turns every code into a message in the chat that says what happened and what to do.
  //
  // The way is chosen once, at start:
  // * "account" - inside a Claude viewer (window.claude exists): the viewer's own Claude through
  //   claude.use("sample"), on the viewer's Claude account.  A page inside claude.ai may contact no
  //   other address, so this is the only way there; whether the viewer offers Claude to the page is
  //   known once use("sample") has answered.
  // * "none" - outside a Claude viewer: the console has no chat.

  let route = "none";
  let sample = null;
  const inFlight = new Map();
  let busyCalls = 0;
  // Set when a call was refused for the rest of this view (consent declined, Claude disabled):
  // the footer must not go on saying that Claude is available.  Same codes as labmux_browser._PERMANENT.
  const PERMANENT = ["not_granted", "sampling_disabled", "capability_disabled", "not_declared", "capability_removed"];
  let refusedFor = "";

  function tier() {
    const chosen = load(TIER_KEY);
    return TIERS.includes(chosen) ? chosen : "default";
  }

  function swallow(onText) {
    return (text) => {
      try {
        onText(text);
      } catch {
        // the conversation has moved on; nothing to show
      }
    };
  }

  async function askAccount(request, onText, signal) {
    const chosen = tier();
    try {
      if (!sample) throw { code: "capability_disabled", message: "sample is not available in this view" };
      const value = await sample.json(request.turns, {
        cache: false,
        modelTier: chosen,
        signal,
        onText: ({ text }) => onText(text),
      });
      return { ok: true, value, tier: chosen };
    } catch (error) {
      const e = error && typeof error === "object" ? error : { message: String(error) };
      if (PERMANENT.includes(String(e.code))) refusedFor = String(e.code);
      return {
        ok: false,
        code: String(e.code || "upstream_error"),
        message: String(e.message || ""),
        reason: e.reason ? String(e.reason) : undefined,
      };
    }
  }

  async function askClaude(requestJson, onText) {
    const request = JSON.parse(requestJson);
    const controller = new AbortController();
    inFlight.set(request.id, controller);
    busyCalls += 1;
    showClaudeStatus();
    try {
      return JSON.stringify(await askAccount(request, swallow(onText), controller.signal));
    } finally {
      inFlight.delete(request.id);
      busyCalls -= 1;
      showClaudeStatus();
    }
  }

  function abortClaude(id) {
    const controller = inFlight.get(String(id));
    if (controller) controller.abort();
  }

  async function findClaude() {
    const runtime = window.claude;
    if (!runtime || typeof runtime.use !== "function") return null;
    try {
      const found = await Promise.race([
        runtime.use("sample"),
        new Promise((resolve) => setTimeout(() => resolve(null), CLAUDE_WAIT_MS)),
      ]);
      return typeof found === "function" ? found : null;
    } catch {
      return null;
    }
  }

  // -- the footer -------------------------------------------------------------------------------

  function showClaudeStatus() {
    const status = $("page-claude-status");
    if (!status) return;
    const busy = busyCalls > 0;
    let text;
    if (route === "account") {
      text = busy
        ? "Asking Claude on your Claude account (" + tier() + " tier; an answer takes 5-60 s)..."
        : refusedFor
          ? "Claude: cannot be asked from this view (" + refusedFor + "); the chat says why and what to do."
          : sample
            ? "Claude: on your Claude account"
            : "Claude: not available in this view.";
    } else {
      text = "Claude: not available in this view.";
    }
    status.dataset.busy = String(busy);
    status.textContent = text;
    const tierLabel = $("page-tier") && $("page-tier").closest("label");
    if (tierLabel) tierLabel.hidden = !(route === "account" && sample && !refusedFor);
  }

  // -- start ----------------------------------------------------------------------------------

  function loadScript(url) {
    return new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = url;
      script.onload = resolve;
      script.onerror = () => reject(new Error("could not load " + url));
      document.head.append(script);
    });
  }

  const here = (path) => new URL(path, document.baseURI).href;

  /** One of this page's own files, whole, reporting the bytes as they arrive. */
  async function download(path, arrived) {
    let response;
    try {
      response = await realFetch(here(path));
    } catch (error) {
      throw new Error("could not download " + path + " (" + String(error && error.message ? error.message : error) + ")");
    }
    if (!response.ok) throw new Error("could not download " + path + " (the answer was " + response.status + ")");
    if (!response.body || typeof response.body.getReader !== "function") {
      const whole = new Uint8Array(await response.arrayBuffer());
      arrived(whole.length);
      return whole;
    }
    const reader = response.body.getReader();
    const parts = [];
    let size = 0;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      parts.push(value);
      size += value.length;
      arrived(value.length);
    }
    const whole = new Uint8Array(size);
    let at = 0;
    for (const part of parts) {
      whole.set(part, at);
      at += part.length;
    }
    return whole;
  }

  // -- Pyodide's archives, put back together -----------------------------------------------------

  const CRC_TABLE = (() => {
    const table = new Uint32Array(256);
    for (let n = 0; n < 256; n += 1) {
      let c = n;
      for (let k = 0; k < 8; k += 1) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
      table[n] = c >>> 0;
    }
    return table;
  })();

  function crc32(bytes) {
    let c = 0xffffffff;
    for (let i = 0; i < bytes.length; i += 1) c = CRC_TABLE[(c ^ bytes[i]) & 0xff] ^ (c >>> 8);
    return (c ^ 0xffffffff) >>> 0;
  }

  /**
   * An uncompressed zip archive of entries ([name, bytes]) in one fixed form - the same bytes as
   * assemble() in build.py: stored, dated 1980-01-01, no extra fields, no comment.
   */
  function assemble(entries) {
    const names = entries.map(([name]) => encoder.encode(name));
    let size = 22;
    entries.forEach(([, data], i) => {
      size += 30 + 46 + 2 * names[i].length + data.length;
    });
    const out = new Uint8Array(size);
    const view = new DataView(out.buffer);
    const placed = [];
    let at = 0;
    entries.forEach(([name, data], i) => {
      const crc = crc32(data);
      const flags = /^[\x00-\x7f]*$/.test(name) ? 0 : 0x0800;
      placed.push({ offset: at, crc, flags });
      view.setUint32(at, 0x04034b50, true);
      view.setUint16(at + 4, 20, true);
      view.setUint16(at + 6, flags, true);
      view.setUint16(at + 12, 0x21, true);
      view.setUint32(at + 14, crc, true);
      view.setUint32(at + 18, data.length, true);
      view.setUint32(at + 22, data.length, true);
      view.setUint16(at + 26, names[i].length, true);
      out.set(names[i], at + 30);
      out.set(data, at + 30 + names[i].length);
      at += 30 + names[i].length + data.length;
    });
    const directory = at;
    entries.forEach(([, data], i) => {
      const { offset, crc, flags } = placed[i];
      view.setUint32(at, 0x02014b50, true);
      view.setUint16(at + 4, 20, true);
      view.setUint16(at + 6, 20, true);
      view.setUint16(at + 8, flags, true);
      view.setUint16(at + 14, 0x21, true);
      view.setUint32(at + 16, crc, true);
      view.setUint32(at + 20, data.length, true);
      view.setUint32(at + 24, data.length, true);
      view.setUint16(at + 28, names[i].length, true);
      view.setUint32(at + 42, offset, true);
      out.set(names[i], at + 46);
      at += 46 + names[i].length;
    });
    view.setUint32(at, 0x06054b50, true);
    view.setUint16(at + 8, entries.length, true);
    view.setUint16(at + 10, entries.length, true);
    view.setUint32(at + 12, at - directory, true);
    view.setUint32(at + 16, directory, true);
    return out;
  }

  async function sha256(bytes) {
    if (!(window.crypto && crypto.subtle && typeof crypto.subtle.digest === "function")) return null;
    const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
    return Array.from(digest, (b) => b.toString(16).padStart(2, "0")).join("");
  }

  // What Pyodide asks for by address and this script answers from memory (see the note at the top).
  const held = new Map();
  function hold(path, bytes, type) {
    held.set(here(path), { bytes, type });
  }
  function address(input) {
    try {
      if (typeof input === "string") return new URL(input, document.baseURI).href;
      if (input instanceof URL) return input.href;
      if (input && typeof input.url === "string") return input.url;
    } catch {
      // not an address this script knows
    }
    return "";
  }

  /** Download Python's and labmux's files, with a progress line; returns them by path. */
  async function downloadAll(manifest) {
    const total = manifest.downloads.reduce((sum, [, size]) => sum + size, 0);
    const megabytes = (n) => (n / 1e6).toFixed(1);
    const line = $("page-boot-progress");
    let got = 0;
    const show = () => {
      if (line) line.textContent = megabytes(Math.min(got, total)) + " of " + megabytes(total) + " MB";
    };
    show();
    const files = new Map();
    await Promise.all(
      manifest.downloads.map(async ([path]) => {
        files.set(
          path,
          await download(path, (n) => {
            got += n;
            moved = performance.now();
            slow("");
            show();
          }),
        );
      }),
    );
    return files;
  }

  /** Put Pyodide's archives back together and hold them for Pyodide's requests; returns the lock file. */
  async function prepareRuntime(manifest, files) {
    const decoder = new TextDecoder("utf-8", { fatal: true });
    const json = (path) => JSON.parse(decoder.decode(files.get(path)));
    const stdlib = json(RUNTIME + "stdlib.json");
    const packages = json(RUNTIME + "packages.json");
    const built = [[stdlib.name, assemble(stdlib.files.map(([name, text]) => [name, encoder.encode(text)]))]];
    for (const archive of packages.archives) {
      const entries = archive.files.map(([name, text]) => [name, encoder.encode(text)]);
      for (const [name, file] of archive.wasm) entries.push([name, files.get(RUNTIME + file)]);
      built.push([archive.name, assemble(entries)]);
    }
    for (const [name, bytes] of built) {
      const expected = manifest.archives[name];
      const found = await sha256(bytes);
      if (!expected || bytes.length !== expected.bytes || (found !== null && found !== expected.sha256)) {
        throw new Error("Python's files arrived damaged (" + name + ")");
      }
      hold(RUNTIME + name, bytes, "application/zip");
    }
    hold(RUNTIME + "pyodide.asm.wasm", files.get(RUNTIME + "pyodide.asm.wasm"), "application/wasm");
    return packages.lock;
  }

  /** loadPyodide, except that a WebAssembly module the browser refuses is an error, not a silent wait. */
  function startPython(lock) {
    return new Promise((resolve, reject) => {
      const warn = console.warn;
      let refused = false;
      console.warn = function (...args) {
        // Pyodide's loader only warns ("wasm instantiation failed!", then the reason) and waits for ever.
        if (refused) {
          refused = false;
          reject(new Error("this browser could not start Python's WebAssembly module (" + String(args[0]) + ")"));
        } else if (args[0] === "wasm instantiation failed!") {
          refused = true;
        }
        return warn.apply(console, args);
      };
      window
        .loadPyodide({ indexURL: here(RUNTIME), packageBaseUrl: here(RUNTIME), lockFileContents: lock })
        .then(resolve, reject)
        .finally(() => {
          console.warn = warn;
        });
    });
  }

  function write(py, path, text) {
    py.FS.mkdirTree(path.slice(0, path.lastIndexOf("/")));
    py.FS.writeFile(path, text);
  }

  const started = performance.now();
  const timings = {};
  const runtime = {};
  let labProxy = null;
  let cookie = null;

  async function boot() {
    route = window.claude ? "account" : "none";
    const claude = route === "account" ? findClaude() : Promise.resolve(null);
    await whenDom();
    shimForms();
    begin("download");
    const script = loadScript(here(RUNTIME + "pyodide.js"));
    script.catch(() => {}); // reported below, in order
    const manifest = JSON.parse(new TextDecoder().decode(await download("manifest.json", () => {})));
    const files = await downloadAll(manifest);
    await script;
    timings.download = performance.now() - started;
    begin("pyodide");
    const lock = await prepareRuntime(manifest, files);
    const labmuxFiles = JSON.parse(new TextDecoder().decode(files.get("python.json")));
    files.clear();
    const py = await startPython(lock);
    timings.pyodide = performance.now() - started;
    begin("packages");
    const problems = [];
    await py.loadPackage(PACKAGES, { messageCallback: () => {}, errorCallback: (text) => problems.push(String(text)) });
    held.clear();
    const missing = PACKAGES.filter((name) => !(name in py.loadedPackages));
    if (missing.length) {
      throw new Error("Python could not install " + missing.join(", ") + (problems.length ? " (" + problems.join("; ").slice(0, 600) + ")" : ""));
    }
    timings.packages = performance.now() - started;
    runtime.pyodide = py.version;
    runtime.python = String(py.runPython("import platform; platform.python_version()"));
    runtime.packages = Object.keys(py.loadedPackages);
    begin("labmux");
    for (const [path, text] of Object.entries(labmuxFiles.labmux)) write(py, LIB + "/" + path, text);
    for (const [path, text] of Object.entries(labmuxFiles.bridge)) write(py, LIB + "/" + path, text);
    for (const [path, text] of Object.entries(labmuxFiles.bench)) write(py, BENCH + "/" + path, text);
    py.runPython("import sys; sys.path.insert(0, " + JSON.stringify(LIB) + ")");
    timings.labmux = performance.now() - started;
    begin("claude");
    sample = await claude;
    showClaudeStatus();
    begin("lab");
    const browser = py.pyimport("labmux_browser");
    const options = { saved_json: load(SAVED_KEY) || "{}" };
    // The console gets a chat only when the viewer offers Claude to the page; without one it shows its
    // own "chat is not available" box with the page's reason and the steps to a copy of one's own.
    if (sample) {
      const channel = browser.page_channel(askClaude, abortClaude);
      options.ask = channel.get(0);
      options.abort = channel.get(1);
      channel.destroy();
    }
    labProxy = await browser.start.callKwargs(BENCH, token, options);
    timings.lab = performance.now() - started;
    begin("console");
    const tierSelect = $("page-tier");
    if (tierSelect) {
      tierSelect.value = tier();
      tierSelect.addEventListener("change", () => {
        keep(TIER_KEY, tierSelect.value);
        showClaudeStatus();
      });
    }
    showClaudeStatus();
    step("console", "done");
    current = "";
    clearInterval(watch);
    slow("");
    timings.ready = performance.now() - started;
    const overlay = $("page-boot");
    if (overlay) overlay.hidden = true;
    return labProxy;
  }

  const ready = boot();
  ready.catch((error) => {
    clearInterval(watch);
    const message = error && error.message ? error.message : String(error);
    failed(
      "The lab could not be started in this page: " +
        message.slice(-1500) +
        "\n\nReload the page to try again. Nothing was changed anywhere: everything here ran in your browser.",
    );
  });

  // -- the console's API, answered inside the page --------------------------------------------

  function abortError() {
    return new DOMException("The request was aborted.", "AbortError");
  }

  function apiPath(input) {
    const raw = typeof input === "string" ? input : input instanceof URL ? input.pathname + input.search : null;
    if (raw === null || !/^\/api(\/|\?|$)/.test(raw)) return null;
    const cut = raw.indexOf("?");
    return cut < 0 ? { path: raw, query: "" } : { path: raw.slice(0, cut), query: raw.slice(cut + 1) };
  }

  function takeCookie(value) {
    const found = /^labmux_session=([^;]*)/.exec(value);
    if (!found) return;
    cookie = !found[1] || /max-age=0/i.test(value) ? null : found[1];
  }

  async function answer(target, init) {
    const method = String(init.method || "GET").toUpperCase();
    const signal = init.signal || null;
    if (signal && signal.aborted) throw abortError();
    let lab;
    try {
      lab = await ready;
    } catch {
      throw new TypeError("Failed to fetch: the lab in this page did not start");
    }
    if (signal && signal.aborted) throw abortError();
    const body = init.body == null ? "" : String(init.body);
    const headers = [];
    new Headers(init.headers || {}).forEach((value, name) => headers.push([name, value]));
    headers.push(["host", HOST]);
    // What a browser adds from the console's own page: Origin on a change, fetch metadata always.
    if (method !== "GET" && method !== "HEAD") headers.push(["origin", ORIGIN]);
    headers.push(["sec-fetch-site", "same-origin"], ["sec-fetch-mode", "cors"], ["sec-fetch-dest", "empty"]);
    if (body) headers.push(["content-length", String(encoder.encode(body).length)]);
    if (cookie) headers.push(["cookie", "labmux_session=" + cookie]);
    const exchange = lab.request(method, target.path, target.query, JSON.stringify(headers), body);
    let finished = false;
    const finish = () => {
      if (finished) return;
      finished = true;
      exchange.disconnect();
      exchange.destroy();
    };
    // Draining after the end: the application may still send its final messages.
    const next = async () => (finished ? null : (await exchange.next()) ?? null);
    let first;
    try {
      first = JSON.parse(await next());
    } catch (error) {
      finish();
      throw new TypeError("Failed to fetch: " + String(error));
    }
    if (!first || first.type !== "start") {
      finish();
      throw new TypeError("Failed to fetch: the console sent no answer (" + JSON.stringify(first) + ")");
    }
    const responseHeaders = new Headers();
    for (const [name, value] of first.headers) {
      if (name.toLowerCase() === "set-cookie") takeCookie(value);
      else responseHeaders.append(name, value);
    }
    if (target.path.startsWith("/api/automations") && method !== "GET" && first.status < 300) {
      keep(SAVED_KEY, String(lab.saved_automations()));
    }
    let streamController = null;
    const stream = new ReadableStream({
      start(controller) {
        streamController = controller;
      },
      async pull(controller) {
        for (;;) {
          let raw;
          try {
            raw = await next();
          } catch (error) {
            finish();
            controller.error(error);
            return;
          }
          if (raw == null) {
            finish();
            controller.close();
            return;
          }
          const message = JSON.parse(raw);
          if (message.type !== "body") {
            finish();
            controller.error(new TypeError("the console failed: " + message.message));
            return;
          }
          if (message.body) controller.enqueue(encoder.encode(message.body));
          if (!message.more) {
            finish();
            controller.close();
            return;
          }
          if (message.body) return;
        }
      },
      cancel() {
        finish();
      },
    });
    if (signal) {
      signal.addEventListener(
        "abort",
        () => {
          const wasOpen = !finished;
          finish();
          if (wasOpen) {
            try {
              streamController.error(abortError());
            } catch {
              // already closed
            }
          }
        },
        { once: true },
      );
    }
    const empty = [101, 103, 204, 205, 304].includes(first.status) || method === "HEAD";
    if (empty) stream.cancel();
    return new Response(empty ? null : stream, { status: first.status, headers: responseHeaders });
  }

  window.fetch = function fetch(input, init) {
    const target = apiPath(input);
    if (target !== null) return answer(target, init || {});
    const found = held.size ? held.get(address(input)) : undefined;
    if (found) {
      // One of Pyodide's archives, or its WebAssembly module, which this script already has.
      return Promise.resolve(
        new Response(found.bytes, {
          status: 200,
          headers: { "content-type": found.type, "content-length": String(found.bytes.length) },
        }),
      );
    }
    return realFetch(input, init);
  };

  // -- what the console's page and the tests may ask of this script ---------------------------

  window.labmuxPage = Object.freeze({
    /** The operator token, for the console's sign-in (the way a sign-in link would give it). */
    signInToken: () => token,
    /** Resolves true when the lab and its console are ready, false if they could not be started. */
    ready: ready.then(
      () => true,
      () => false,
    ),
    /** How long each stage took (ms since this script started), for the tests and the curious. */
    timings: () => ({ ...timings }),
    /** Whether the chat can ask Claude in this view. */
    claudeAvailable: () => Boolean(sample),
    /** The way to Claude in this view: "account" (inside a Claude viewer) or "none". */
    claudeRoute: () => route,
    /** What runs here: Pyodide's and Python's versions and the packages Pyodide installed. */
    runtime: () => ({ ...runtime }),
  });
})();
