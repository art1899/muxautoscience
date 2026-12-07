# labmux in the browser: the playable demonstration

A web page that *is* the labmux demonstration: labmux's own Python code running in the browser
under Pyodide, labmux's real operator console page, the simulated demo bench
(`examples/demo/lab.yaml`), and a chat that asks Claude to plan and run the work through labmux's
own agent loop - every tool call still goes through labmux's checks, the person's approvals and its
limits. The authors have not seen this page's chat answered by a real Claude inside claude.ai (see
"What was tested, and what was not"). Nothing here is a deployment of labmux, and this is not how labmux
talks to Claude in a real installation (see "What is not the same" below). Where to try it, and what
has been tried, in short: [docs/browser-demo.md](../../docs/browser-demo.md).

The page is built once, by `build.py`, and published as a claude.ai artifact:
<https://claude.ai/artifact/7bCK2LKdQgEztQy4bYKKY2>. Inside the claude.ai viewer the chat asks Claude on
the viewer's own Claude account (the viewer's `claude.use("sample")`). There is no other way to Claude in
the page.

For the chat with Claude, visitors are told:

* Create or log in to your Claude account
* Reopen the given link and click the duplicate button on the top left drop down menu
* Enjoy :)

A visitor who is not the page's owner gets the shared page without Claude. In a copy of their own
(claude.ai's "duplicate") they are its owner, and the chat asks Claude on their own Claude account:
claude.ai asks them to allow it on the first call, and the usage counts against their own account.

## The way to Claude

`page/labmux_browser.py` (`PageClaudeBackend`) builds the conversation as turns - a leading user turn
with labmux's system prompt (as labmux's agent loop gives it, with the bench's `agent.instructions`), the
eleven tools with their descriptions and input schemas, and the instruction to answer with ONE JSON object
`{"say": "...", "calls": [{"tool": "...", "args": {...}}]}`, with what is particular to this page (the
console renders Markdown, to be used sparingly; there is no terminal, so saving is the "Save as an
automation" button on a finished protocol job; the calls of one reply run one after another, and one that
waits for an approval holds up the rest; an approval request is a card under the tool call, with checks to
tick and Approve or Deny before its time runs out); then the person's messages, Claude's
earlier replies, labmux's tool results and console notes. The backend turns `calls` into tool calls for
labmux's agent loop; `say` is shown as it streams. `page/bridge.js` (`askClaude`) carries the turns to
Claude inside a Claude viewer (`window.claude` exists): `sample.json(turns, {cache: false, modelTier,
signal, onText})`. The footer offers the viewer's tiers (quick, default, complex) and says whether Claude
can be asked ("Claude: on your Claude account", or why not). A page inside claude.ai may send requests
(fetch, XHR, WebSocket) to no address but its own and two font hosts (the viewer's content security
policy: `connect-src 'self' blob:` and the two font hosts); this page asks no other address for anything.

Every rejection of a call becomes a reply in the chat that says what happened and what to do: consent
declined (`not_granted`), Claude disabled for the account or organization, a view that does not offer
Claude (then the three steps above), a rate or usage limit (the page does not ask again by itself), a
refusal, a conversation too long, an expired claude.ai session, a reply that is not one JSON object, an
empty reply, Stop, and anything else. A refusal that holds for the view (consent declined, Claude disabled
or not offered) is not asked again: later messages and a new chat get the same answer.

When Claude cannot be asked (the page opened outside a Claude viewer, or a view that does not offer
Claude to the page), the console is built without a model and shows its own "chat is not available" box
with the page's reason and the three steps above; devices, approvals, the emergency stop and jobs work
as usual.

## Layout

| Path | What it is |
| --- | --- |
| `build.py` | Writes the site from a labmux source tree (read only): `--repo` (default `$LABMUX_REPO`, else the repository that holds this folder), `--out` (default `site/` here), `--runtime` (default `runtime/pyodide-0.29.0/`). |
| `page/bridge.js` | The page's own script: starts Pyodide and the lab, answers the console's `/api/...` requests inside the page, the way to Claude through the viewer. |
| `page/labmux_browser.py` | The Python glue: builds the bench and the console, drives the console's ASGI application, and the model backend that asks Claude through the page. Not part of labmux. |
| `page/page.css` | Styles of the start overlay and the footer. |
| `tools/fetch_runtime.py` | Downloads Pyodide 0.29.0's five core files and every package archive the build needs from cdn.jsdelivr.net into `runtime/pyodide-0.29.0/`, each checked against its SHA-256 (pinned in `build.py`, or in the lock file); skips files already there and correct. |
| `tools/viewer_like_server.py` | Serves a folder as the claude.ai viewer serves an artifact (its content security policy; 415 for kinds of file it does not serve). |
| `tools/try_boot.py` | Starts a built site in Chromium and reports the start (`--viewer`: with the stand-in for the viewer's Claude). |
| `tools/wasm_check.js` | With Node (`node examples/browser/tools/wasm_check.js examples/browser/site`): checks that each WebAssembly module of a built site is valid and lists its sections and imports. |
| `tests/` | `pytest` + Playwright tests; stand-ins for the viewer's Claude (`tests/stubs/claude_*.js`): the scripted demonstration (`claude_demo.js`), a reply that arrives over seconds (`claude_slow.js`), and viewers that refuse or offer no Claude. |

Build and test, from the repository's top directory, in an environment with labmux installed with its
`dev` and `e2e` extras and Chromium for Playwright (`python -m pip install -e '.[dev,e2e]'`, then
`python -m playwright install chromium`):

```bash
python examples/browser/tools/fetch_runtime.py
```

```bash
python examples/browser/build.py
```

```bash
python -m pytest examples/browser/tests -q
```

The build goes to `examples/browser/site/`; `--out` writes elsewhere, and `--repo` (or `LABMUX_REPO`)
builds from another labmux tree. `python examples/browser/tools/try_boot.py examples/browser/site` starts
a build in Chromium and reports the start.

The browser tests build the page, serve it as the viewer would, and drive Chromium. A test that opens the
page fails if the page asks any other address for anything: a request that reaches the network, and one
that the viewer's content security policy stops in the page (which never reaches the network, so it is
caught from the browser's report of it); the contexts of those tests also route https://api.anthropic.com
to a guard that fails the test (the page never talks to the Claude API). The tests in which the start is
made to fail on purpose (`test_page_boot.py`) do not all make these checks. labmux's own test command,
`python -m pytest tests`, does not collect the browser tests; CI runs them in a job of their own
(`browser-demo` in `.github/workflows/ci.yml`).

## How the page is built

* `index.html`, `app.js`, `dom.js`, `sse.js`, `markdown.js`, `app.css`, `favicon.svg`: labmux's console
  page from `src/labmux/web/static/`, changed only by the replacements listed in `build.py`
  (`CHANGES`, below). Each must match its source exactly once, or the build stops and names the file
  and text.
* `bridge.js`, `page.css`: this demonstration's script and styles, as they are in `page/`.
* `python.json`: labmux's package as text (every file under `src/labmux` except byte-code), the glue
  module, the demo bench's `lab.yaml`, and the commit the page was built from (`labmux_commit`, with
  `+dirty` after it when labmux's package, `build.py`, `page/` or the bench differ from that commit).
* `pyodide/`: Pyodide v0.29.0, shipped with the page (the viewer lets a page fetch only its own files
  and serves no archives): `pyodide.js`, `pyodide.asm.js` and `pyodide.asm.wasm` unchanged; its archives
  (standard library and the packages labmux needs) as what is in them - text files in `stdlib.json` and
  `packages.json`, compiled parts as `.wasm` files - put back together by the page byte for byte and
  checked against the SHA-256 in `manifest.json`. No archive is shipped.
* `manifest.json`, `THIRD-PARTY-NOTICES.txt` (also in the footer under "Software in this page").

At start (`bridge.js`): load Pyodide from the page's own files; install pydantic, PyYAML, jsonschema,
typing-extensions, Starlette and anyio; write labmux's files; find the way to Claude (inside a viewer:
`claude.use("sample")`, given up on after 12 s); then `labmux_browser.start()` builds the bench with
`labmux.config.build_lab`, starts it, and builds the real console with `labmux.web.create_app` - the
same arguments `labmux serve` passes. The console gets a chat when the viewer offers Claude to the page.
The overlay lists these steps and, if one fails, says which and what to do.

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
| `index.html` | `/favicon.svg`, `/app.css`, `/app.js` made relative | The page is not served at the root. |
| `index.html` | `page.css` and `bridge.js` added before `app.js` | The bridge must replace `fetch` before the console's first request. |
| `index.html` | Start overlay after `<body>` | Shows the start steps and a plain message if something fails. |
| `index.html` | Footer before `</body>` | The honesty line, whether Claude can be asked, the tier setting. |
| `index.html` | Sign-in note text | Was "A sign-in code came with the link you opened... removed from the address bar", untrue here; now says the page made its own code. |
| `app.js` | One line in `showSignIn()` takes the page's token as `pendingToken` | Sign-in without typing a code, by the console's own path for a code from a link. |
| `app.js` | The "Or operate the lab from an MCP client" remedy removed | No MCP client can reach a lab inside a web page. |

## What was tested, and what was not

Tested here (Chromium through Playwright, `tests/`), with stand-ins answering for the viewer's Claude:
the scripted demonstration scenario (`examples/demo/scenario.py`, played by `tests/stubs/claude_demo.js`),
including what each call carries (the turns, the tier, no cache) and that each call of a conversation
starts with what the call before it sent; the tier setting; the reply's `say` shown as it arrives; Stop
while Claude is being asked and while the reply arrives; a reply that breaks off part-way; a viewer that
declines consent, one that answers with a rate limit, one that offers no Claude, one that never answers,
and no viewer at all (the chat panel with the three steps); that the page asks no other address for
anything, never api.anthropic.com, and ships no API-key way; the start overlay and its failures; the page
in the frame the viewer uses and in a frame that blocks forms; saved automations across a reload; the
build; that git would commit this folder's source and nothing else (no built site, download, cache or
file over 300 KB); the runtime download against a local server. Outside the browser
(`tests/test_labmux_browser.py`): the backend's contract, the turns, each failure's message, and that past
the size limit the conversation sent stays the same from call to call except once per batch of shortened
results.

Tried outside the tests:

* **The page in an emulation of the claude.ai artifact viewer** (it serves the viewer's own shell code),
  not on claude.ai itself: the page started within seconds and asked no other address for anything, and
  the sign-in worked. For the page's owner the viewer offered Claude to the page; for a visitor who may
  only view, it did not, and the chat panel then showed the three steps above. For a signed-out visitor
  the emulation refused to show a page made of several files at all (so: sign in first). The chat there
  was answered by a stand-in for the viewer's Claude, not by Claude. The script that drove it depended on
  that one machine's tooling and is not in this repository.
* **The page's protocol with a real Claude.** A fresh Claude was given the turns the page builds, through
  a file bridge, and carried the whole demonstration scenario through them: all 18 of its replies were one
  JSON object in the right form. The page's way to Claude was not used for this. The wording of the
  leading turn was changed afterwards, from what its replies showed (Markdown is rendered; there is no
  terminal; the calls of a reply run one after another; where an approval card appears); the changed
  wording has not been run with a fresh Claude.
* **Reported by the repository's owner** on claude.ai: the shared link does not give the chat to another
  person's Claude account or to a signed-out browser window. That is why visitors are sent to make a copy
  of their own.

Not tested, and not known:

* **The duplicate itself**: only a person can make a copy on claude.ai; the authors have not checked that
  the chat in such a copy answers.
* **A real Claude answering inside the real claude.ai viewer**, driven from the build environment. There
  is no record here of the page's chat being answered by Claude.
* The page has been run in Chromium only.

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
  per such batch, not on every call. The chat and the audit log name the model `claude-via-page`; each
  reply also names it as `claude-via-page, <tier> tier`.
* **Older dependencies.** Pyodide 0.29.0 has pydantic 2.10.6 and jsonschema 4.23.0; labmux declares
  pydantic >= 2.12 and jsonschema >= 4.25. The demonstration works with them; labmux's test-suite has
  not been run on them.
* **No lock on the state directory.** Pyodide has no `fcntl`; a stand-in that does nothing is
  installed (one tab is one process with a private file system).
* **State lives in memory.** The audit log, the emergency-stop latch, jobs and sessions vanish on
  reload; only saved automations (and the chosen tier) are kept in `localStorage`.
* **Only the simulated bench.** labmux's drivers for real instruments are in `python.json` but can reach
  nothing; there is no MCP endpoint and no command line.
* **Timing.** asyncio runs on the browser's event loop; a tab in the background has its timers slowed
  by the browser, and the simulated bench with it.

## Publishing

* **claude.ai artifact**: publish every file of the build (`site/`) with its path as the served path
  (`index.html` first), then declare the capability `{"sample": {}}`. A copy is published at
  <https://claude.ai/artifact/7bCK2LKdQgEztQy4bYKKY2> (public). It is republished by hand from a build of
  a pushed commit, so it can lag behind this folder; `labmux_commit` in its `python.json` names the commit.
* The source of this folder is: `README.md`, `.gitignore`, `build.py`, `page/`, `tools/` and `tests/`.
  Everything else here - built sites (`site*/`), `runtime/`, caches and working folders - is ignored by
  git (`tests/test_build.py` asks git what it would commit).
