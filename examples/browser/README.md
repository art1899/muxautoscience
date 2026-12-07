# labmux in the browser: the playable demonstration

A web page that *is* the labmux demonstration: labmux's own Python code running in the browser
under Pyodide, labmux's real operator console page, the simulated demo bench
(`examples/demo/lab.yaml`), and a chat that asks Claude to plan and run the work through labmux's
own agent loop - every tool call still goes through labmux's checks, the person's approvals and its
limits. No chat on this page has yet been answered by Claude (see "What was tested, and what was
not"). Nothing here is a deployment of labmux, and this is not how labmux talks to Claude in a real
installation (see "What is not the same" below). Where to try it, and what has been tried, in short:
[docs/browser-demo.md](../../docs/browser-demo.md).

The page is built in two forms, from the same files:

| Build | Where it is published | How the chat reaches Claude |
| --- | --- | --- |
| `--target artifact` (default) | a claude.ai artifact | on the viewer's own Claude account (the viewer's `claude.use("sample")`) |
| `--target web` | an ordinary website (GitHub Pages) | with the visitor's own Anthropic API key, through the official Claude API library, straight to api.anthropic.com |

## The two ways to Claude

Both ways send Claude the same thing and read the same answer: `page/labmux_browser.py`
(`PageClaudeBackend`) builds the conversation as turns - a leading user turn with labmux's system
prompt (as labmux's agent loop gives it, with the bench's `agent.instructions`), the eleven tools with
their descriptions and input schemas, and the instruction to answer with ONE JSON object
`{"say": "...", "calls": [{"tool": "...", "args": {...}}]}`, with what is particular to this page (the
console renders Markdown, to be used sparingly; there is no terminal, so saving is the "Save as an
automation" button on a finished protocol job; the calls of one reply run one after another, and one that
waits for an approval holds up the rest; an approval request is a card under the tool call, with checks to
tick and Approve or Deny before its time runs out); then the person's messages, Claude's
earlier replies, labmux's tool results and console notes. The backend turns `calls` into tool calls for
labmux's agent loop; `say` is shown as it streams. `page/bridge.js` (`askClaude`) carries the turns to
Claude by one of two transports, chosen once when the page starts:

**On your Claude account** (inside a Claude viewer: `window.claude` exists). `sample.json(turns,
{cache: false, modelTier, signal, onText})`. The footer offers the viewer's tiers (quick, default,
complex). A page inside claude.ai may contact no address but its own (the viewer's content security
policy: `connect-src 'self' blob:` and two font hosts), so the API-key way is never offered there, and
the footer says so in one sentence - whether or not the viewer offers Claude to the page.

**With your API key** (web build, outside a viewer). The visitor gives a key in a dialog built into the
page (a password field; nothing is submitted anywhere). What the dialog says, and what the page does:

* The key stays in this browser. It is sent only to api.anthropic.com, together with the chat's
  messages and what the simulated lab reports. Usage is charged to the key's account. A key is
  created in the Claude Console (platform.claude.com/settings/keys).
* By default the key is kept in memory for this tab only (gone on reload). "Remember in this browser"
  (an explicit choice, unticked) stores it in `localStorage`; "Forget the key" removes it from memory
  and storage. Pasted text is trimmed; an empty key is refused, and so is a key with characters a
  request header cannot carry (curly quotes copied with it, for example); nothing else about its form
  is checked. A key the API rejects (401) is no longer remembered.
* **A remembered key can be read by every page of the same address.** `localStorage` belongs to the
  page's origin. On GitHub Pages that is `https://art1899.github.io`, which every GitHub Pages site of
  that account shares: any of those pages, or any script they include, could read a remembered key. The
  dialog says this next to the choice, naming the address. A key kept for the tab only is not affected.
  Publishing the page on an origin of its own (a custom domain for the Pages site) avoids this.
* "Forget the key", or a different key, stops any call to Claude that is still open, so the library does
  not send the old key again when it retries.
* The key is never written into the page's text, an attribute, the address, a log line, an error
  message or the audit log, and never sent anywhere but api.anthropic.com - not through the console's
  `/api` bridge, not into Python (labmux_browser sees only the reply). The library is given a `fetch`
  that refuses any other address and follows no redirect (the Messages API does not redirect; a
  followed redirect would send the conversation again to the address it names, and in some browsers the
  key). The web build also carries its own content security policy (`default-src 'self'`,
  `connect-src 'self' blob: https://api.anthropic.com`; the whole policy is `WEB_CSP` in `build.py`):
  the browser loads scripts, styles, images and fonts only from the page's own address, and lets the
  page's network requests (fetch, XHR, WebSocket, EventSource) go only to that address and
  api.anthropic.com, whatever script asks. A policy does not cover navigation: a link that is followed, or a script that changes the
  page's address, could still carry data to another address. The page's own script does neither; the one
  link in the key dialog (to the Claude Console) carries nothing.
* What goes to api.anthropic.com with each call: the key, the turns (the instructions, the chat's
  messages, labmux's tool results), the settings below, the browser's usual request headers, and the
  library's own `x-stainless-*` headers: the names and versions of the browser and the operating system,
  the processor architecture, the library's language and version, the retry count, the timeout and the
  helper used.
* The library is the official Anthropic TypeScript SDK, `@anthropic-ai/sdk` 1.17.0, bundled into one ES
  module (`vendor/anthropic-sdk.js`, built by `sdk/`), loaded only when the key way is first needed,
  with `dangerouslyAllowBrowser: true` (the SDK then adds `anthropic-dangerous-direct-browser-access:
  true`; it sends the key as `Authorization: Bearer ...` and `anthropic-version: 2026-10-21`).
* Each call streams one message (`messages.stream`, or `beta.messages.stream` where fallbacks are sent):
  model `claude-opus-5-5` by default (the footer offers `claude-sonnet-5-5` and `claude-haiku-5-5`, which
  cost less), `max_tokens` 64000, `thinking: {type: "adaptive"}`, `output_config: {effort: "medium"}`, no
  system prompt (the instructions are the leading turn, as on the other way), and for Opus 5.5 and Sonnet
  5.5 server-side fallbacks on a policy decline (`fallbacks: "default"`, beta
  `server-side-fallback-2026-07-01`; if the API refuses that option with a 400, the request is sent once
  without it and the option is not sent again in that tab). Two cache breakpoints: after the constant
  instructions of the first turn, and after the conversation so far, before the closing reminder that
  moves on every call - so each call can read what the previous one wrote. These settings follow the
  Claude API documentation (the claude-api skill: default model, adaptive thinking, effort `medium` as
  Opus 5.5's starting point, 64000 for a streamed request, the prompt-caching placement patterns).
* The reply's text is read as ONE JSON object: the whole text, or else exactly one reply-shaped object
  (one with `say` or `calls`) among stray text - a code fence, a sentence, braces in prose; none or
  several is the same failure as on the other way. Retries: the library retries overloads, server errors
  and lost connections before a reply has begun as it does by default (twice, after the wait the API asks
  for); the page tells it not to after a rate limit, or when an overloaded API asks for a wait longer than
  10 s (the person is told at once instead of waiting in silence); the page itself never asks again on
  its own. A stream that has begun is not sent again.
* Every failure becomes a reply in the chat with what happened and what to do: no key yet (and the key
  dialog opens), a key a request cannot carry, key not accepted (401), key not allowed to use the model
  (403/404), billing (402), rate or spending limit (429), overloaded or server error (5xx/529, also inside
  a stream), no connection (also a connection lost while the reply arrives, or a redirect), a copy of the
  page whose content security policy blocks api.anthropic.com (then: "this copy of the page may not
  contact api.anthropic.com"), the library not loading, a refusal, a reply cut off at the 64000-token
  limit, an empty reply, a reply that is not one JSON object, a call stopped because the key was
  forgotten or replaced.

The footer always says which way is in use: "Claude: on your Claude account", "Claude: with your API
key (model ...)", "Claude: enter an Anthropic API key to chat" (with the button), or why Claude is not
available. The line "nothing leaves this page except the chat's messages to Claude" is true for both
ways: on the key way the key and the library's headers (above) go with those messages, to
api.anthropic.com only.

When neither way can work (the artifact build opened outside a viewer, or a viewer without Claude), the
console is built without a model and shows its own "chat is not available" box with the page's reason
and remedies; devices, approvals, the emergency stop and jobs work as usual.

## Layout

| Path | What it is |
| --- | --- |
| `build.py` | Writes the site from a labmux source tree (read only): `--repo` (default `$LABMUX_REPO`, else the repository that holds this folder), `--target artifact|web`, `--out` (default `site/` here for the artifact target, `site-web/` for the web target). |
| `page/bridge.js` | The page's own script: starts Pyodide and the lab, answers the console's `/api/...` requests inside the page, the two ways to Claude, the key dialog. |
| `page/labmux_browser.py` | The Python glue: builds the bench and the console, drives the console's ASGI application, and the model backend that asks Claude through the page. Not part of labmux. |
| `page/page.css` | Styles of the start overlay, the footer and the key dialog. |
| `sdk/` | `package.json` and `package-lock.json` pinning `@anthropic-ai/sdk` 1.17.0 and esbuild 0.28.2 exactly; `npm run build` (`bundle.mjs`) writes `dist/anthropic-sdk.js` (one ES module, not minified), `dist/THIRD-PARTY-LICENSES.txt` and `dist/bundle.json`. `.npmrc` turns off install scripts. |
| `tools/fetch_runtime.py` | Downloads Pyodide 0.29.0's five core files and every package archive the build needs from cdn.jsdelivr.net into `runtime/pyodide-0.29.0/`, each checked against its SHA-256 (pinned in `build.py`, or in the lock file); skips files already there and correct. |
| `tools/viewer_like_server.py` | Serves a folder as the claude.ai viewer serves an artifact (its content security policy; 415 for kinds of file it does not serve), or with `--plain` as an ordinary website. |
| `tools/try_boot.py` | Starts a built site in Chromium and reports the start; never calls the real API. |
| `tools/wasm_check.js` | With Node (`node examples/browser/tools/wasm_check.js examples/browser/site`): checks that each WebAssembly module of a built site is valid and lists its sections and imports. |
| `tests/` | `pytest` + Playwright tests; stand-ins for the viewer's Claude (`tests/stubs/claude_*.js`) and for the Claude API: on the wire (`tests/claude_api_stand_in.py`, a Playwright route) and, for replies that arrive over time, inside the page (`tests/stubs/claude_api_streaming.js`). |

Build and test, from the repository's top directory, in an environment with labmux installed with its
`dev` and `e2e` extras and Chromium for Playwright (`python -m pip install -e '.[dev,e2e]'`, then
`python -m playwright install chromium`). Node 22 and npm are needed only to bundle the SDK, which
`build.py --target web` also does itself when `sdk/dist/` is missing or out of date:

```bash
python examples/browser/tools/fetch_runtime.py
```

```bash
(cd examples/browser/sdk && npm ci && npm run build)
```

```bash
python examples/browser/build.py --target artifact
```

```bash
python examples/browser/build.py --target web
```

```bash
python -m pytest examples/browser/tests -q
```

The builds go to `examples/browser/site/` and `examples/browser/site-web/`; `--out` writes elsewhere, and
`--repo` (or `LABMUX_REPO`) builds from another labmux tree. `python examples/browser/tools/try_boot.py
examples/browser/site` starts a build in Chromium and reports the start (`--plain` serves it as an ordinary
website, for the web build).

The browser tests build both targets, serve the artifact build as the viewer would and the web build as an
ordinary website, and drive Chromium; they take about eight minutes. Every test fails if the page asks any
other address for anything, and every browser context routes https://api.anthropic.com to the stand-in or
to a guard that fails the test. labmux's own test command, `python -m pytest tests`, does not collect them;
CI runs them in a job of their own (`browser-demo` in `.github/workflows/ci.yml`).

## How the page is built

* `index.html`, `app.js`, `dom.js`, `sse.js`, `markdown.js`, `app.css`, `favicon.svg`: labmux's console
  page from `src/labmux/web/static/`, changed only by the replacements listed in `build.py`
  (`CHANGES`, below). Each must match its source exactly once, or the build stops and names the file
  and text.
* `bridge.js`, `page.css`: this demonstration's script and styles. The web build writes the library's
  path into one line of `bridge.js` (`SDK_MODULE`); the artifact build leaves it empty, so that build
  never offers the key way, ships no library and names none.
* `python.json`: labmux's package as text (every file under `src/labmux` except byte-code), the glue
  module, the demo bench's `lab.yaml`, and the commit the page was built from (`labmux_commit`, with
  `+dirty` after it when labmux's package, `build.py`, `page/` or the bench differ from that commit).
* `pyodide/`: Pyodide v0.29.0, shipped with the page (the viewer lets a page fetch only its own files
  and serves no archives): `pyodide.js`, `pyodide.asm.js` and `pyodide.asm.wasm` unchanged; its archives
  (standard library and the packages labmux needs) as what is in them - text files in `stdlib.json` and
  `packages.json`, compiled parts as `.wasm` files - put back together by the page byte for byte and
  checked against the SHA-256 in `manifest.json`. No archive is shipped.
* `manifest.json`, `THIRD-PARTY-NOTICES.txt` (also in the footer under "Software in this page").
* Web build only: `vendor/anthropic-sdk.js` and `vendor/anthropic-sdk-LICENSES.txt` (the licence texts of
  the SDK and the four packages bundled with it: @opentelemetry/api, @stablelib/base64, fast-sha256,
  standardwebhooks), listed in the notices.

At start (`bridge.js`): load Pyodide from the page's own files; install pydantic, PyYAML, jsonschema,
typing-extensions, Starlette and anyio; write labmux's files; find the way to Claude (inside a viewer:
`claude.use("sample")`, given up on after 12 s); then `labmux_browser.start()` builds the bench with
`labmux.config.build_lab`, starts it, and builds the real console with `labmux.web.create_app` - the
same arguments `labmux serve` passes. The console gets a chat whenever a way to Claude can work - on the
key way also before a key is given. The overlay lists these steps and, if one fails, says which and what
to do.

The console's requests: `bridge.js` replaces `window.fetch` for paths under `/api`. Each request
becomes an ASGI exchange with the console application inside Pyodide (`labmux_browser.Exchange`), with
the headers a browser sends from the console's own page (`Host` of the one allowed name
`in-browser.labmux.invalid`, `Origin` on a change, `Sec-Fetch-Site: same-origin`); the response comes
back message by message, so the event streams are live. The session cookie is kept by `bridge.js`.
Nothing listens anywhere.

Sign-in: the console's own sign-in stays. The page makes a 256-bit token at start and hands it to the
console's sign-in where a token from a sign-in link would arrive, so the person types only a name,
recorded as the approver. The token is never put into the address or the page.

Saved automations are kept across reloads in `localStorage` (the YAML of each file); everything else
starts fresh on reload. Forms: where a frame blocks form submission, `bridge.js` turns a press of a
submit button (or Enter) into the submit event the console listens for; nothing is submitted anywhere.

## What was changed in the console's files, and why

All changes are made by `build.py` (`CHANGES`); `dom.js`, `sse.js`, `markdown.js`, `app.css` and
`favicon.svg` are byte-for-byte labmux's.

| File | Change | Why |
| --- | --- | --- |
| `index.html` | Web build only: a content security policy (`WEB_CSP`: `default-src 'self'`, `connect-src 'self' blob: https://api.anthropic.com`, ...) first in `<head>` | The page loads only its own files and makes network requests only to its own address and the Claude API (a website such as GitHub Pages sets no policy; the viewer sets its own). Navigation is not covered by a policy. |
| `index.html` | `/favicon.svg`, `/app.css`, `/app.js` made relative | The page is not served at the root. |
| `index.html` | `page.css` and `bridge.js` added before `app.js` | The bridge must replace `fetch` before the console's first request. |
| `index.html` | Start overlay after `<body>` | Shows the start steps and a plain message if something fails. |
| `index.html` | Footer before `</body>` (web build: with the model choice, the key button and the key dialog) | The honesty line, which way to Claude is in use, the tier or model setting. |
| `index.html` | Sign-in note text | Was "A sign-in code came with the link you opened... removed from the address bar", untrue here; now says the page made its own code. |
| `app.js` | One line in `showSignIn()` takes the page's token as `pendingToken` | Sign-in without typing a code, by the console's own path for a code from a link. |
| `app.js` | The "Or operate the lab from an MCP client" remedy removed | No MCP client can reach a lab inside a web page. |

## What was tested, and what was not

Tested here (Chromium through Playwright, `tests/`): the scripted demonstration scenario
(`examples/demo/scenario.py`) through both ways, with a stand-in answering for Claude (the same scripted
conversation, `tests/stubs/claude_demo.js`); that the web build's policy makes the browser refuse an
image, a script, a style sheet and a fetch from another address; what each API request carries (the key
header, `anthropic-version`, the browser-access header, the beta header, the library's `x-stainless-*`
headers, model, `stream`, `max_tokens`, thinking, effort, fallbacks, the turns, the two cache marks) and
that nothing goes anywhere else, also when the API stand-in answers with a redirect (to another address,
or to the page's own); that the key is not in `localStorage` unless remembered, that Forget removes it,
that a rejected key is no longer remembered, that the dialog names the address whose pages can read a
remembered key, and that the key appears nowhere in the page's HTML, text, attributes, console output,
the audit log, the console's `/api` traffic or any request but those to api.anthropic.com; that Forget
or a new key stops the library's retries with the old key; a key with characters a request cannot
carry, given in the dialog or kept from before; each failure's message, and the model the chat names
then; an overloaded API asking for a long and for a short wait; a message before a key; Stop while a
request is open and while the reply arrives; the reply's `say` shown as it arrives; a connection lost
and an error event in the middle of a stream; the reply parser on plausible replies (stray braces and
quotes in prose, fences, two objects); the model choice; the fallback option refused once; a reply after
a server-side fallback; a copy behind a policy that blocks the API; the artifact build inside a
stand-in viewer (no key way offered, nothing requested elsewhere, the sentence about why); the page in
the frame the viewer uses and in a frame that blocks forms; the builds of both targets (with the web
build's policy); that git would commit this folder's source and nothing else (no built site, download,
cache or file over 300 KB); the runtime download against a local server. Outside the browser (`tests/test_labmux_browser.py`): the backend's contract, the
turns, each failure's message, and that past the size limit the conversation sent stays the same from
call to call except once per batch of shortened results (the prompt cache's prefix).

Tried outside the tests:

* **The page's protocol with a real Claude.** A fresh Claude was given the turns the page builds and
  carried the whole demonstration scenario through them: all 18 of its replies were one JSON object in
  the right form. Neither of the page's two ways to Claude was used for this. The wording of the leading turn was changed afterwards, from what its replies showed
  (Markdown is rendered; there is no terminal; the calls of a reply run one after another; where an
  approval card appears); the changed wording has not been run with a fresh Claude.
* **The cross-site preflight.** Anthropic's API answered a preflight (`OPTIONS`) from another origin for
  the headers the SDK sends with `access-control-allow-origin: *`. No request with a key followed it.
* **The artifact build in a local emulator of the claude.ai artifact viewer** (it serves the viewer's own
  shell code), not on claude.ai itself: the page started and the sign-in worked there. The chat there
  was answered by a stand-in for the viewer's Claude, not by Claude. The script that drove it depended
  on that one machine's tooling and is not in this repository.

Not tested, and not known:

* **The real Claude API has not been called with a key by anyone for this page.** The tests play it with
  stand-ins written from the documentation (server-sent events for a streamed message, an error event in
  a stream, the JSON error bodies, CORS headers assumed as the API sends them to a browser). Whether the
  real API accepts every request as the page sends it (in particular `fallbacks: "default"` with its beta
  header), which response headers it exposes to a browser (the stand-ins expose `retry-after` and
  `retry-after-ms`; if the real API does not, the library cannot see the wait it asks for and uses its
  own 0.5-8 s backoff), and how a real fallback's stream looks, is unverified.
* The in-page streaming stand-in (`tests/stubs/claude_api_streaming.js`) answers before the browser's
  network stack: the tests that use it (the reply arriving over time, Stop in the middle, a lost
  connection, an error event in a stream) do not exercise CORS or the browser's own headers.
* There is no record here of the page's chat being answered by Claude through either of its two ways:
  the fresh Claude above was not reached through them, and in the viewer emulator a stand-in answered.
* The Pages workflow (`.github/workflows/pages.yml`) and the CI job `browser-demo` have not run on GitHub
  yet. The major versions of the actions they name exist (checked through jsDelivr's copy of the
  actions' repositories; github.com was not reachable from here).
* The page has been run in Chromium only; whether other browsers drop the `Authorization` header on a
  cross-origin redirect does not matter here (no redirect is followed), but nothing else was checked in
  them either.

## What is not the same as a real labmux installation

* **No server and no network.** The console application is called inside the page. The gate
  (Host, Origin, fetch metadata, content type, authentication) still runs on every request, but the
  headers it judges are written by `bridge.js`, so here it is not what keeps other sites out: the
  browser's own origin isolation is. The session cookie lives in `bridge.js`'s memory.
* **Claude is asked through the page, not through labmux's Anthropic client**
  (`labmux.agent.anthropic`). No native tool use, no system prompt (the instructions are a leading
  user turn), the whole conversation is re-sent on every call, no reasoning is shown, and no token usage
  is counted. When the conversation passes 200 KiB, the oldest tool results are shortened, enough of them
  at once to bring it under 150 KiB, and they stay shortened: what is sent changes in an early turn once
  per such batch, not on every call, so on the key way the prompt cache goes on reading the conversation
  between batches. The chat and the audit log name the model `claude-via-page` (account way) or
  `claude-via-api-key` (key way); each reply also names it as `claude-via-page, <tier> tier` or
  `<model> (your API key, via the page)`.
* **Older dependencies.** Pyodide 0.29.0 has pydantic 2.10.6 and jsonschema 4.23.0; labmux declares
  pydantic >= 2.12 and jsonschema >= 4.25. The demonstration works with them; labmux's test-suite has
  not been run on them.
* **No lock on the state directory.** Pyodide has no `fcntl`; a stand-in that does nothing is
  installed (one tab is one process with a private file system).
* **State lives in memory.** The audit log, the emergency-stop latch, jobs and sessions vanish on
  reload; only saved automations (and, if the visitor asks, the API key) are kept in `localStorage`.
* **Only the simulated bench.** labmux's drivers for real instruments are in `python.json` but can reach
  nothing; there is no MCP endpoint and no command line.
* **Timing.** asyncio runs on the browser's event loop; a tab in the background has its timers slowed
  by the browser, and the simulated bench with it.

## Publishing

* **claude.ai artifact**: publish every file of the artifact build (`site/`) with its path as the served
  path (`index.html` first), then declare the capability `{"sample": {}}`. A copy is published at
  <https://claude.ai/artifact/7bCK2LKdQgEztQy4bYKKY2> (public). It is republished by hand from a build of
  a pushed commit, so it can lag behind this folder; `labmux_commit` in its `python.json` names the commit.
* **GitHub Pages**: `.github/workflows/pages.yml` downloads the runtime, bundles the SDK with `npm ci`,
  builds `--target web --repo .` into `_site` and deploys it - once GitHub Pages is switched on for the
  repository with GitHub Actions as its source (Settings, Pages, Source: GitHub Actions), which only the
  repository's owner can do. Until then its first job asks the GitHub API whether Pages is on, finds it
  off, says so in a notice and skips the build and the deployment; the run succeeds. It runs on a push to
  `main` that changes labmux's package, this folder, the demo bench or the workflow, and by hand.
* The source of this folder is: `README.md`, `.gitignore`, `build.py`, `page/`, `sdk/` (`package.json`,
  `package-lock.json`, `.npmrc`, `.gitignore`, `entry.js`, `bundle.mjs`), `tools/` and `tests/`.
  Everything else here - built sites (`site*/`), `runtime/`, `sdk/node_modules/`, `sdk/dist/`,
  `sdk-research/`, caches and working folders - is ignored by git (`tests/test_build.py` asks git what it
  would commit).
* Once Pages is on, the page will be at `https://art1899.github.io/muxautoscience/`, an origin shared with
  every other GitHub Pages site of that account (see "A remembered key" above). A custom domain for the
  Pages site gives it an origin of its own.
