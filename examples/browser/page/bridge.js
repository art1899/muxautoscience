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
//   askClaude() with the conversation and gets Claude's reply back.  Two ways,
//   one protocol (see "Claude: two ways, one protocol" below): inside a Claude
//   viewer, the viewer's own Claude through claude.use("sample"), on the
//   viewer's Claude account; on an ordinary website (the web build), the
//   visitor's own Anthropic API key, with the official Claude API library
//   (which only the web build ships, and the page loads only when first
//   needed), straight to api.anthropic.com.
//
// Nothing here sends anything anywhere except the chat's messages to Claude
// (on the API-key way with the key, to api.anthropic.com only), and nothing
// is fetched from anywhere but this page's own address.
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
  const SDK_MODULE = ""; // build.py --target web names the Claude API library here
  const MODEL_KEY = "labmux-browser-demo.model";
  // The visitor's API key is written here only when they tick "Remember in this browser".
  const API_KEY_KEY = "labmux-browser-demo.anthropic-api-key";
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
  function drop(key) {
    try {
      storage.removeItem(key);
    } catch {
      // nothing kept, or nothing can be done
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

  // -- Claude: two ways, one protocol ----------------------------------------------------------
  //
  // labmux_browser's model backend calls askClaude(requestJson, onText).  The request is
  // {id, turns, cache: {lead, tail}}: the whole conversation as turns that start and end on a user
  // turn (the first one leads with labmux's instructions and tools), and where the constant
  // instructions end in the first turn and the closing reminder starts in the last one (in UTF-16
  // units).  onText gets the reply's text so far while it streams.  The answer is JSON text:
  // {ok: true, value, tier, route} or {ok: false, code, message, ...}; labmux_browser turns every
  // code into a message in the chat that says what happened and what to do.
  //
  // The way is chosen once, at start:
  // * "account" - inside a Claude viewer (window.claude exists): the viewer's own Claude through
  //   claude.use("sample"), on the viewer's Claude account.  A page inside claude.ai may contact no
  //   other address, so this is the only way there, whether or not the viewer offers Claude.
  // * "key" - anywhere else, in the web build only (SDK_MODULE names the library): the visitor's own
  //   Anthropic API key, with the official Claude API library, to api.anthropic.com.
  // * "none" - neither (the artifact build opened outside a viewer): the console has no chat.

  let route = "none";
  let inViewer = false;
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
      return { ok: true, value, tier: chosen, route: "account" };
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
      const ask = route === "key" ? askWithKey : askAccount;
      return JSON.stringify(await ask(request, swallow(onText), controller.signal));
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

  // -- Claude with the visitor's own API key ---------------------------------------------------
  //
  // The key lives in this closure (apiKey) and, only if the visitor ticks "Remember in this
  // browser", in localStorage under API_KEY_KEY.  It is never written into the page's text, an
  // attribute, the address, a log line, an error message or anything Python sees (labmux_browser
  // gets only the reply), and the library is given a fetch that sends nothing to any address but
  // api.anthropic.com and follows no redirect.  Forgetting or replacing the key stops every call that is
  // open, so the library's retries do not send the old key again.
  //
  // The request follows the Claude API documentation for this kind of call: the default model,
  // Claude Opus 5.5 (Sonnet 5.5 and Haiku 5.5 cost less and can be chosen in the footer); adaptive
  // thinking with effort "medium" (Opus 5.5's own default, set explicitly as the documentation
  // asks, and its suggested starting point); max_tokens 64000, the documentation's value for a
  // streamed request (thinking counts toward it); streamed; server-side fallbacks on a policy
  // decline ("default", beta server-side-fallback-2026-07-01) for the two models that take them.
  // No system prompt: the instructions are the leading user turn, exactly as on the account way.
  // Two cache breakpoints: after the constant instructions (the same for every call of a chat), and
  // after the conversation so far (before the closing reminder, which moves on every call), so that
  // each call reads what the previous one wrote.

  const API_HOST = "https://api.anthropic.com";
  const MODELS = [
    ["claude-opus-5-5", "Claude Opus 5.5 (default)"],
    ["claude-sonnet-5-5", "Claude Sonnet 5.5 (costs less)"],
    ["claude-haiku-5-5", "Claude Haiku 5.5 (costs least)"],
  ];
  const WITH_FALLBACKS = ["claude-opus-5-5", "claude-sonnet-5-5"];
  const FALLBACK_BETA = "server-side-fallback-2026-07-01";
  const MAX_TOKENS = 64000;
  const EFFORT = "medium";
  // An overloaded API that asks for a longer pause than this gets no retry: the person is told at once.
  const LONGEST_RETRY_WAIT_MS = 10000;
  // The reason a call is aborted when the key it carries is forgotten or replaced.
  const KEY_CHANGED = "key_changed";

  let apiKey = null;
  let keyRemembered = false;
  // "" | "rejected" (the API answered 401) | "unsendable" (a request header cannot carry it)
  let keyProblem = "";
  let policyBlocked = false;
  let sdkFailed = "";
  let sdkLoading = null;
  let client = null;
  // Set when the API refused a request with fallbacks (400) and took it without: not sent again in this tab.
  let fallbacksOff = false;

  // A copy of the page whose content security policy does not allow api.anthropic.com cannot use a key.  (The web
  // build's own policy allows it: a violation of a policy that names the API is a redirect from it to elsewhere -
  // reported under the API's address - which apiFetch refuses before any policy is asked, and is not this.)
  document.addEventListener("securitypolicyviolation", (event) => {
    const allowsApi = String(event.originalPolicy || "")
      .split(/[\s;]+/)
      .includes(API_HOST);
    if (String(event.blockedURI || "").startsWith(API_HOST) && !allowsApi) {
      policyBlocked = true;
      showClaudeStatus();
    }
  });

  function chosenModel() {
    const chosen = load(MODEL_KEY);
    return MODELS.some(([id]) => id === chosen) ? chosen : MODELS[0][0];
  }

  /** The text with the key taken out (an error message must never carry it). */
  function clean(text) {
    let out = String(text || "");
    if (apiKey) out = out.split(apiKey).join("[the key]");
    return out.slice(0, 600);
  }

  function failure(code, message, extra) {
    return { ok: false, code, message: clean(message), ...(extra || {}) };
  }

  function loadSdk() {
    if (!sdkLoading) {
      sdkLoading = import(new URL(SDK_MODULE, document.baseURI).href).then(
        (module) => {
          if (typeof module.default !== "function") throw new Error("the module holds no Claude API client");
          sdkFailed = "";
          return module;
        },
        (error) => {
          sdkLoading = null; // the next message tries again
          sdkFailed = String(error && error.message ? error.message : error).slice(0, 200);
          throw error;
        },
      );
    }
    return sdkLoading;
  }

  /** How long a response asks to wait before the next try, in ms (retry-after-ms or retry-after), or 0. */
  function waitAsked(headers) {
    const ms = parseFloat(headers.get("retry-after-ms") || "");
    if (ms > 0) return ms;
    const after = headers.get("retry-after");
    if (!after) return 0;
    const seconds = parseFloat(after);
    const wait = Number.isNaN(seconds) ? Date.parse(after) - Date.now() : seconds * 1000;
    return wait > 0 ? wait : 0;
  }

  /**
   * The library's fetch: api.anthropic.com only, never through a redirect, and no retry by the library after
   * a rate limit or when the API asks for a long wait.
   */
  async function apiFetch(input, init) {
    const url = address(input);
    if (!url.startsWith(API_HOST + "/")) throw new TypeError("this page sends the API key to " + API_HOST + " only");
    // The Messages API does not redirect.  A redirect would send the whole conversation again to the address it
    // names (and, in some browsers, the key), so none is followed: the request fails like a lost connection.
    const response = await realFetch(input, { ...(init || {}), redirect: "error" });
    // The page never asks again by itself after a rate limit (the person decides), and does not keep the chat
    // waiting in silence when an overloaded API asks for a long pause: the library obeys x-should-retry.
    // Other overloads, server errors and lost connections it retries as it does by default.
    const stop =
      response.status === 429 || (response.status >= 500 && waitAsked(response.headers) > LONGEST_RETRY_WAIT_MS);
    if (!stop) return response;
    const headers = new Headers(response.headers);
    headers.set("x-should-retry", "false");
    return new Response(response.body, { status: response.status, statusText: response.statusText, headers });
  }

  function clientFor(sdk) {
    if (!client) {
      client = new sdk.default({
        apiKey,
        baseURL: API_HOST,
        dangerouslyAllowBrowser: true,
        fetch: apiFetch,
        logLevel: "off",
        openTelemetry: false,
      });
    }
    return client;
  }

  /** The turns as the Messages API's messages, with the two cache breakpoints (see above). */
  function apiMessages(request) {
    const turns = request.turns;
    const cache = request.cache || {};
    const lead = Math.max(0, Math.floor(Number(cache.lead) || 0));
    const tail = Math.max(0, Math.floor(Number(cache.tail) || 0));
    const last = turns.length - 1;
    return turns.map((turn, index) => {
      const text = String(turn.content);
      if (turn.role !== "user") return { role: turn.role, content: text };
      const cuts = [];
      if (index === 0 && lead > 0 && lead <= text.length) cuts.push(lead);
      if (index === last && tail > 0 && text.length - tail > (cuts.length ? cuts[0] : 0)) cuts.push(text.length - tail);
      if (!cuts.length) return { role: "user", content: text };
      const blocks = [];
      let from = 0;
      for (const at of cuts) {
        blocks.push({ type: "text", text: text.slice(from, at), cache_control: { type: "ephemeral" } });
        from = at;
      }
      if (from < text.length) blocks.push({ type: "text", text: text.slice(from) });
      return { role: "user", content: blocks };
    });
  }

  /**
   * The one JSON object in a reply: the whole text, or else exactly ONE reply-shaped object (one with "say" or
   * "calls") among stray text - a code fence, a sentence, braces in prose.  None, or more than one, is a failure.
   */
  function oneObject(text) {
    const isObject = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
    const isReply = (value) => isObject(value) && ("say" in value || "calls" in value);
    try {
      const whole = JSON.parse(text.trim());
      if (isObject(whole)) return { ok: true, value: whole };
    } catch {
      // not JSON as a whole: look for the object inside
    }
    // Where the object that opens at `start` closes (strings skipped), or -1 if it never does.
    const closing = (start) => {
      let depth = 0;
      let inString = false;
      let escaped = false;
      for (let i = start; i < text.length; i += 1) {
        const c = text[i];
        if (inString) {
          if (escaped) escaped = false;
          else if (c === "\\") escaped = true;
          else if (c === '"') inString = false;
        } else if (c === '"') {
          inString = true;
        } else if (c === "{") {
          depth += 1;
        } else if (c === "}") {
          depth -= 1;
          if (depth === 0) return i;
        }
      }
      return -1;
    };
    const found = [];
    // A reply object opens with `{` and then a key (or closes at once); a brace in prose usually does not.  A
    // candidate that does not parse, or never closes, was prose: the search goes on from the next brace.
    const opening = /\{\s*["}]/g;
    let from = 0;
    for (let tries = 0; tries < 1000; tries += 1) {
      opening.lastIndex = from;
      const match = opening.exec(text);
      if (!match) break;
      const at = match.index;
      const end = closing(at);
      let value;
      try {
        value = end < 0 ? undefined : JSON.parse(text.slice(at, end + 1));
      } catch {
        value = undefined;
      }
      if (isObject(value)) {
        if (isReply(value)) found.push(value);
        from = end + 1; // what is inside a whole object belongs to it
      } else {
        from = at + 1;
      }
    }
    return found.length === 1 ? { ok: true, value: found[0] } : { ok: false, count: found.length };
  }

  /** One streamed call; resolves with the final message. */
  async function streamReply(sdk, model, messages, fallbacks, onText, signal) {
    const api = clientFor(sdk);
    const params = {
      model,
      max_tokens: MAX_TOKENS,
      thinking: { type: "adaptive" },
      output_config: { effort: EFFORT },
      messages,
    };
    const stream = fallbacks
      ? api.beta.messages.stream({ ...params, betas: [FALLBACK_BETA], fallbacks: "default" }, { signal })
      : api.messages.stream(params, { signal });
    let soFar = "";
    stream.on("streamEvent", (event) => {
      // Another model takes over after a policy decline: its text is the reply from here on.
      if (event.type === "content_block_start" && event.content_block && event.content_block.type === "fallback") soFar = "";
    });
    stream.on("text", (delta) => {
      soFar += delta;
      onText(soFar);
    });
    return await stream.finalMessage();
  }

  function reading(message, model) {
    if (message.stop_reason === "refusal") return failure("refused", "Claude declined (stop_reason refusal)");
    const blocks = Array.isArray(message.content) ? message.content : [];
    const textOf = (list) => list.filter((block) => block.type === "text").map((block) => block.text).join("");
    // After a policy decline another model may continue (server-side fallback): a "fallback" block marks
    // each switch, and its "to" names the model that wrote what follows.
    const switched = blocks.map((block) => block.type).lastIndexOf("fallback");
    const served = switched >= 0 && blocks[switched].to && blocks[switched].to.model ? blocks[switched].to.model : message.model;
    const candidates = [textOf(blocks.slice(switched + 1))];
    if (switched >= 0) candidates.push(textOf(blocks));
    for (const text of candidates) {
      const found = oneObject(text);
      if (found.ok) return { ok: true, value: found.value, tier: String(served || model), route: "key" };
    }
    // Cut off before the object was complete (or before any text, the budget spent on thinking): not the same
    // as a malformed reply - sending the same again would be cut off again.
    if (message.stop_reason === "max_tokens") {
      return failure("truncated", "the reply was cut off at the token limit", { max_tokens: MAX_TOKENS });
    }
    if (!candidates[0].trim()) return failure("empty_completion", "the reply held no text (stop_reason " + message.stop_reason + ")");
    return failure("invalid_json", "the reply was not one JSON object (stop_reason " + message.stop_reason + ")");
  }

  async function failureFor(sdk, error, model, signal) {
    const said = error && error.message ? error.message : String(error);
    if (error instanceof sdk.APIUserAbortError || (signal && signal.aborted)) {
      if (signal && signal.reason === KEY_CHANGED) {
        return failure("cancelled", "the API key was forgotten or replaced", { reason: KEY_CHANGED });
      }
      return failure("cancelled", "stopped");
    }
    if (error instanceof sdk.APIConnectionError) {
      // A request the page's policy blocks fails like a lost connection; the browser reports the block separately.
      await new Promise((resolve) => setTimeout(resolve, 50));
      return failure(policyBlocked ? "blocked_by_policy" : "unreachable", said);
    }
    const status = typeof error.status === "number" ? error.status : undefined;
    const extra = { status, model };
    if (error instanceof sdk.AuthenticationError) {
      keyProblem = "rejected";
      // A rejected key is not kept for the next visit (it stays in this tab until it is replaced or forgotten).
      const wasRemembered = keyRemembered;
      if (keyRemembered) {
        drop(API_KEY_KEY);
        keyRemembered = false;
      }
      openKeyDialog(
        "The API did not accept the key you gave (401)" +
          (wasRemembered ? "; it is no longer remembered in this browser" : "") +
          ". Enter another key.",
      );
      return failure("key_rejected", said, extra);
    }
    if (error instanceof sdk.PermissionDeniedError || error instanceof sdk.NotFoundError) {
      return failure("key_not_allowed", said, extra);
    }
    if (error instanceof sdk.PaymentRequiredError) return failure("billing", said, extra);
    if (error instanceof sdk.RateLimitError) {
      const spend = error.errorCode === "enforced_spend_limit_reached";
      return failure("rate_limited", said, { ...extra, reason: spend ? "spend_limit" : undefined });
    }
    if (error instanceof sdk.ContentTooLargeError) return failure("prompt_too_large", said, extra);
    if (error instanceof sdk.BadRequestError) return failure("invalid_request", said, extra);
    if (error instanceof sdk.APIError) {
      // A failure inside the stream has no status; the documentation says to go by its type.
      const type = error.type || "";
      if (type === "rate_limit_error") return failure("rate_limited", said, extra);
      if ((status !== undefined && status >= 500) || type === "overloaded_error" || type === "api_error") {
        return failure("overloaded", said, extra);
      }
    }
    return failure("upstream_error", said, extra);
  }

  async function askWithKey(request, onText, signal) {
    if (policyBlocked) return failure("blocked_by_policy", "the page's content security policy blocks " + API_HOST);
    if (!apiKey) {
      openKeyDialog("The chat needs an API key before it can ask Claude.");
      return failure("no_key", "no API key has been given");
    }
    if (!sendable(apiKey)) {
      // Only a key kept from before can get here: the dialog refuses such a key when it is given.
      keyProblem = "unsendable";
      openKeyDialog(UNSENDABLE);
      return failure("key_unsendable", "the key cannot be put in a request header");
    }
    let sdk;
    try {
      sdk = await loadSdk();
    } catch (error) {
      showClaudeStatus();
      return failure("sdk_unavailable", error && error.message ? error.message : String(error));
    }
    const model = chosenModel();
    const messages = apiMessages(request);
    let fallbacks = !fallbacksOff && WITH_FALLBACKS.includes(model);
    for (let attempt = 0; ; attempt += 1) {
      try {
        const message = await streamReply(sdk, model, messages, fallbacks, onText, signal);
        if (attempt > 0) fallbacksOff = true;
        keyProblem = "";
        return reading(message, model);
      } catch (error) {
        // An API that refuses the fallback option (400, before any output) gets the request once without it.
        if (fallbacks && attempt === 0 && error instanceof sdk.BadRequestError && !signal.aborted) {
          fallbacks = false;
          continue;
        }
        return await failureFor(sdk, error, model, signal);
      }
    }
  }

  // -- the key dialog and the footer ------------------------------------------------------------

  const UNSENDABLE =
    "The key holds characters that a request cannot carry (for example curly quotes copied with it). Paste the key again.";

  /** Whether this browser can put the key in a request header at all (this checks what can be sent, not the key's form). */
  function sendable(key) {
    try {
      new Headers().append("authorization", "Bearer " + key);
      return true;
    } catch {
      return false;
    }
  }

  /** Stops every call to Claude that is open: it carries a key that is no longer the one to use. */
  function abortForKeyChange() {
    for (const controller of inFlight.values()) controller.abort(KEY_CHANGED);
  }

  function restoreKey() {
    const kept = load(API_KEY_KEY);
    if (kept && kept.trim()) {
      apiKey = kept.trim();
      keyRemembered = true;
    }
  }

  function keyNote(note) {
    const state = $("page-key-state");
    if (!state) return;
    state.textContent =
      note ||
      (!apiKey
        ? "No key is set."
        : keyRemembered
          ? "A key is set and remembered in this browser."
          : "A key is set for this tab only; it is gone when you reload.");
    const forget = $("page-key-forget");
    if (forget) forget.disabled = !apiKey && !load(API_KEY_KEY);
  }

  function keyError(message) {
    const box = $("page-key-error");
    if (!box) return;
    box.textContent = message;
    box.hidden = !message;
  }

  function openKeyDialog(note) {
    const dialog = $("page-key-dialog");
    if (route !== "key" || !dialog) return;
    $("page-key-input").value = "";
    $("page-key-remember").checked = keyRemembered;
    keyError("");
    keyNote(note);
    if (!dialog.open) {
      try {
        dialog.showModal();
      } catch {
        dialog.setAttribute("open", "");
      }
    }
    $("page-key-input").focus();
  }

  function closeKeyDialog() {
    const dialog = $("page-key-dialog");
    if (!dialog) return;
    $("page-key-input").value = "";
    if (dialog.open) dialog.close();
  }

  function useKey() {
    const input = $("page-key-input");
    const value = input.value.trim();
    input.value = "";
    if (!value) {
      keyError("The field is empty: paste a key first.");
      input.focus();
      return;
    }
    if (!sendable(value)) {
      keyError(UNSENDABLE);
      input.focus();
      return;
    }
    if (value !== apiKey) abortForKeyChange();
    apiKey = value;
    client = null;
    keyProblem = "";
    keyRemembered = $("page-key-remember").checked;
    if (keyRemembered) keep(API_KEY_KEY, value);
    else drop(API_KEY_KEY);
    closeKeyDialog();
    showClaudeStatus();
  }

  function forgetKey() {
    // The library would otherwise go on retrying an open call with the forgotten key.
    abortForKeyChange();
    apiKey = null;
    client = null;
    keyRemembered = false;
    keyProblem = "";
    drop(API_KEY_KEY);
    $("page-key-input").value = "";
    $("page-key-remember").checked = false;
    keyError("");
    keyNote("The key is forgotten: it is gone from this tab and from this browser's storage.");
    showClaudeStatus();
  }

  function setUpKeyControls() {
    const models = $("page-model");
    if (models) {
      for (const [id, label] of MODELS) models.append(new Option(label, id));
      models.value = chosenModel();
      models.addEventListener("change", () => {
        keep(MODEL_KEY, models.value);
        showClaudeStatus();
      });
    }
    const button = $("page-key-button");
    if (button) button.addEventListener("click", () => openKeyDialog(""));
    const dialog = $("page-key-dialog");
    if (!dialog) return;
    // A remembered key is readable by every page of this address (on GitHub Pages: every site of the account).
    const origin = $("page-key-origin");
    if (origin && location.origin && location.origin !== "null") origin.textContent = location.origin;
    $("page-key-use").addEventListener("click", useKey);
    $("page-key-forget").addEventListener("click", forgetKey);
    $("page-key-close").addEventListener("click", closeKeyDialog);
    $("page-key-input").addEventListener("keydown", (event) => {
      if (event.key !== "Enter" || event.isComposing) return;
      event.preventDefault();
      useKey();
    });
    // A closed dialog keeps nothing typed into it.
    dialog.addEventListener("close", () => {
      $("page-key-input").value = "";
    });
  }

  function showClaudeStatus() {
    const status = $("page-claude-status");
    if (!status) return;
    const busy = busyCalls > 0;
    let text;
    if (route === "key") {
      const model = chosenModel();
      text = busy
        ? "Asking Claude with your API key (" + model + "; an answer takes 5-60 s)..."
        : policyBlocked
          ? "Claude: this copy of the page may not contact api.anthropic.com, so an API key cannot be used here."
          : sdkFailed
            ? "Claude: the page could not load its Claude API library; reload the page to try again."
            : !apiKey
              ? "Claude: enter an Anthropic API key to chat"
              : keyProblem === "rejected"
                ? "Claude: the API did not accept your key; enter another"
                : keyProblem === "unsendable"
                  ? "Claude: the key holds characters a request cannot carry; enter it again"
                  : "Claude: with your API key (model " + model + ")";
    } else if (route === "account") {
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
    const modelLabel = $("page-model") && $("page-model").closest("label");
    if (modelLabel) modelLabel.hidden = !(route === "key" && !policyBlocked);
    const button = $("page-key-button");
    if (button) {
      button.hidden = !(route === "key" && !policyBlocked);
      button.textContent = apiKey ? "Change or forget the key" : "Enter API key";
    }
    const note = $("page-claude-note");
    if (note) note.hidden = !inViewer;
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
    inViewer = Boolean(window.claude);
    route = inViewer ? "account" : SDK_MODULE ? "key" : "none";
    const claude = inViewer ? findClaude() : Promise.resolve(null);
    if (route === "key") restoreKey();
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
    setUpKeyControls();
    showClaudeStatus();
    begin("lab");
    const browser = py.pyimport("labmux_browser");
    const options = { saved_json: load(SAVED_KEY) || "{}", route };
    // The console gets a chat whenever a way to Claude can work - on the key way also before a key is
    // given: a message sent then is answered with what to do, and the key dialog opens.
    if (sample || route === "key") {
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
    /** Whether the chat can ask Claude in this view (on the key way: once a key is given). */
    claudeAvailable: () => (route === "key" ? !policyBlocked : Boolean(sample)),
    /** The way to Claude in this view: "account" (inside a Claude viewer), "key" (the web build) or "none". */
    claudeRoute: () => route,
    /** What runs here: Pyodide's and Python's versions and the packages Pyodide installed. */
    runtime: () => ({ ...runtime }),
  });
})();
