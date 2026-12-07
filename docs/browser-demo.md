# The demonstration in a web page

labmux's demonstration also runs as a single web page: labmux's own Python code runs in the browser
under Pyodide (Python compiled to WebAssembly, shipped with the page), with labmux's real operator
console, the simulated demo bench of [`examples/demo/lab.yaml`](../examples/demo/lab.yaml) and a chat
that asks Claude to plan and run the work through labmux's own agent loop (not yet seen answered by
Claude: see [What has been tried](#what-has-been-tried-and-what-has-not)). Every tool call Claude makes
still goes through labmux's checks, the person's approvals and its limits. There is no server: the lab
lives in the browser tab, and a reload starts a fresh bench.

The page's source, and the details of how it is built, are in
[`examples/browser/`](../examples/browser/README.md).

## Try it

* **On claude.ai:** <https://claude.ai/artifact/7bCK2LKdQgEztQy4bYKKY2> (public). The chat asks Claude
  on your own Claude account; the viewer is expected to ask you once whether the page may do so (not
  seen here). The copy published there is put up by hand from a build of this repository and can lag
  behind it; its `python.json` names the commit it was built from (see [Publishing](#publishing)).
* **As an ordinary website, with your own Anthropic API key:** the same page is built for GitHub Pages
  by the workflow `.github/workflows/pages.yml` and will be served at
  `https://art1899.github.io/muxautoscience/` once GitHub Pages is switched on for the repository (it
  is not on yet; see [Publishing](#publishing)).

When it starts, the page downloads about 33 MB from its own address (Python, the packages labmux needs,
labmux itself). Sign in with your name (the page makes the console's sign-in code itself), then use the
chat as in [the scenario of demo-runbook.md](demo-runbook.md#the-scenario-step-by-step): describe a
workflow you do by hand, read the plan, approve it, see the results, save it under a name. The
runbook's set-up steps (Codespaces, `labmux serve`) do not apply: on the page the console is already
running.

## The two builds, and who answers

| Build | Published as | Who answers the chat | What the page may contact |
| --- | --- | --- | --- |
| `--target artifact` | a claude.ai artifact | Claude, on the viewer's own Claude account (the viewer's `claude.use("sample")`); the footer offers its quick, default and complex tiers | its own address (and the viewer's two font hosts): the viewer's content security policy allows nothing else, so the API-key way is not offered there |
| `--target web` | an ordinary website (GitHub Pages) | Claude through the Claude API, with an API key the visitor enters in the page (model `claude-opus-5-5` by default; Sonnet 5.5 and Haiku 5.5 can be chosen) | its own address and `https://api.anthropic.com`: the build's content security policy lets the page load files only from its own address and send network requests (fetch, XHR, WebSocket) only to those two; it does not cover navigation, such as a link that is followed |

Both builds send Claude the same thing: a leading turn with labmux's system prompt (as labmux's agent
loop gives it, with the bench's instructions), the eleven tools with their descriptions and input
schemas, and the instruction to answer with one JSON object, `{"say": "...", "calls": [...]}`; then the
conversation. The page turns `calls` into tool calls for labmux's agent loop. This is not how labmux
talks to Claude in an installation, where `labmux.agent.anthropic` uses the API's own tool use
([chat.md](chat.md)).

When neither way can work (the artifact build opened outside a Claude viewer, or a viewer that does
not offer Claude to the page), the console says so in its chat panel; the devices, approvals, the
emergency stop and the jobs work without Claude.

## What is sent where

* **On your Claude account (artifact build):** the conversation goes to Claude through the claude.ai
  viewer, on your account. The page can reach no other address.
* **With your API key (web build):** the key, the conversation (the instructions, your messages,
  labmux's tool results) and the request headers of the Claude API's TypeScript library go to
  `api.anthropic.com`, and nowhere else. Usage is charged to the key's account. The key stays in your
  browser: by default in the tab's memory only (gone on reload); with "Remember in this browser" in
  the browser's storage for the site's address, where every page of that address can read it - on
  GitHub Pages that is `https://art1899.github.io`, which all GitHub Pages sites of that account share.
  "Forget the key" removes it. The key is never written into the page, its address, a log, an error
  message or the audit log.
* **Nothing else leaves the page.** The lab, the console and the audit log run inside the tab; the
  console's requests are answered inside the page.

The full list - each header, the model settings, the retries, every failure and its message - is in
[examples/browser/README.md](../examples/browser/README.md#the-two-ways-to-claude).

## What is simulated, and what is not

* Every instrument is simulated: the eleven instruments of the demo bench, with simulated time running
  100 times faster than real time. Nothing can reach real hardware from the page.
* labmux's code is real: its package as it is in this repository, the operator console's page, the
  agent loop, the safety pipeline, approvals, the emergency stop, jobs and saved automations.
* There is no server, no network and no command line. The audit log, the emergency-stop latch, jobs
  and sessions live in memory; saved automations (and, if you ask, the API key) are kept in the
  browser's storage. Pyodide 0.29.0 brings older versions of pydantic and jsonschema than labmux
  declares. The other differences from an installation are listed in
  [examples/browser/README.md](../examples/browser/README.md#what-is-not-the-same-as-a-real-labmux-installation).

## Building and testing it

From the repository's top directory, in an environment with labmux installed with the `dev` and `e2e`
extras and Chromium for Playwright (`python -m pip install -e '.[dev,e2e]'`, then
`python -m playwright install chromium`). Node 22 and npm are needed for the web build only, to bundle
the Claude API library.

Download Pyodide's files (into `examples/browser/runtime/`, each checked against its SHA-256):

```bash
python examples/browser/tools/fetch_runtime.py
```

Bundle the Claude API library from the exact versions in `examples/browser/sdk/package-lock.json`:

```bash
(cd examples/browser/sdk && npm ci && npm run build)
```

Build the two sites, into `examples/browser/site/` and `examples/browser/site-web/`:

```bash
python examples/browser/build.py --target artifact
```

```bash
python examples/browser/build.py --target web
```

Run the page's tests (about eight minutes; they build both targets themselves, drive Chromium, and
answer for Claude with stand-ins - no test calls the Claude API):

```bash
python -m pytest examples/browser/tests -q
```

labmux's own test command, `python -m pytest tests`, does not run them. CI runs them on every push to
`main` and every pull request, in the job `browser-demo` of `.github/workflows/ci.yml`, after
downloading the runtime, bundling the library and building both targets. Built sites, downloads and
npm's folders are ignored by git.

## Publishing

* **The claude.ai artifact:** every file of the artifact build, with its path as the served path,
  published as one artifact that declares the capability `{"sample": {}}`, by hand. The copy at the
  link above is republished that way from a build of a pushed commit, so it can lag behind this
  repository; its `python.json` names the commit it was built from (`labmux_commit`).
* **GitHub Pages:** the workflow `.github/workflows/pages.yml` builds the web target and deploys it. It
  deploys only once the repository's owner switches GitHub Pages on: Settings, Pages, Source: GitHub
  Actions. Until then its first job asks the GitHub API whether Pages is on, finds that it is not,
  writes the notice "GitHub Pages is not enabled for this repository: nothing was deployed", and the
  build and the deployment are skipped; the run succeeds. After the switch, run the workflow once by
  hand (Actions, "Browser demonstration (GitHub Pages)", Run workflow) or push a change to the
  demonstration; it then deploys to `https://art1899.github.io/muxautoscience/`.

## What has been tried, and what has not

Tried:

* A fresh Claude was given the turns the page builds and carried the whole demonstration scenario
  through the page's protocol: all 18 of its replies were one JSON object in the right form. Neither of
  the page's two ways to Claude was used for this. The leading turn's wording was changed afterwards from what those replies showed (the console renders
  Markdown; there is no terminal, saving is the button on a finished job; the calls of one reply run
  one after another; where an approval card appears). The changed wording has not been run with a
  fresh Claude.
* Anthropic's API answered a cross-site preflight for the headers the Claude API library sends with
  `access-control-allow-origin: *`.
* The artifact build was started in a local emulator of the claude.ai artifact viewer (it serves the
  viewer's own shell code), not on claude.ai itself: the page started and the sign-in worked. The chat
  there was answered by a stand-in for the viewer's Claude.
* The page's tests, in Chromium, with stand-ins for both ways to Claude: the scripted demonstration
  scenario on each way, that the web build's policy makes the browser refuse loads and requests to
  another address, what each request to the API carries, that nothing goes to any other address, where the
  key is and is not kept, and each failure's message.

Not tried:

* **The real Claude API has not been called with a key by anyone.** Whether it accepts every request as
  the page sends it, which response headers it exposes to a browser, and how a server-side fallback
  looks in a real stream are not known.
* There is no record here of the page's chat being answered by Claude through either of its two ways:
  the fresh Claude above was not reached through them, and in the viewer emulator a stand-in answered.
* The Pages workflow and the CI job `browser-demo` have not run on GitHub yet.
* Browsers other than Chromium.
