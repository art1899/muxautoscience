# The demonstration in a web page

labmux's demonstration also runs as a single web page, published as a claude.ai artifact: labmux's
own Python code runs in the browser under Pyodide (Python compiled to WebAssembly, shipped with the
page), with labmux's real operator console, the simulated demo bench of
[`examples/demo/lab.yaml`](../examples/demo/lab.yaml) and a chat that asks Claude to plan and run the
work through labmux's own agent loop (what has been seen working, and what has not, is under
[What has been tried](#what-has-been-tried-and-what-has-not)). Every tool call Claude makes still goes
through labmux's checks, the person's approvals and its limits. There is no server: the lab lives in
the browser tab, and a reload starts a fresh bench.

The page's source, and the details of how it is built, are in
[`examples/browser/`](../examples/browser/README.md).

## Try it

The page: <https://claude.ai/artifact/7bCK2LKdQgEztQy4bYKKY2> (public; open it signed in to Claude).
The copy published there is put up by hand from a build of this repository and can lag behind it; its
`python.json` names the commit it was built from (see [Publishing](#publishing)).

To use it with the chat:

* Create or log in to your Claude account
* Reopen the given link and click the duplicate button on the top left drop down menu
* Enjoy :)

On the shared page a visitor who is not its owner gets the page without Claude. In a copy of your own
(claude.ai's "duplicate") you are its owner, and the chat asks Claude on your own Claude account:
claude.ai asks you to allow it on the first call, and the usage counts against your account.

When it starts, the page downloads about 33 MB from its own address (Python, the packages labmux needs,
labmux itself). Sign in with your name (the page makes the console's sign-in code itself), then use the
chat as in [the scenario of demo-runbook.md](demo-runbook.md#the-scenario-step-by-step): describe a
workflow you do by hand, read the plan, approve it, see the results, save it under a name. The
runbook's set-up steps (Codespaces, `labmux serve`) do not apply: on the page the console is already
running.

## Who answers the chat

Claude, through the claude.ai viewer (the viewer's `claude.use("sample")`), on the Claude account of
the person looking at the page, when the viewer offers Claude to the page: for its owner, so in a copy
of your own. The footer offers the viewer's quick, default and complex tiers. There is no other way to
Claude in the page.

The page sends Claude a leading turn with labmux's system prompt (as labmux's agent loop gives it,
with the bench's instructions), the eleven tools with their descriptions and input schemas, and the
instruction to answer with one JSON object, `{"say": "...", "calls": [...]}`; then the conversation.
The page turns `calls` into tool calls for labmux's agent loop. This is not how labmux talks to Claude
in an installation, where `labmux.agent.anthropic` uses the API's own tool use ([chat.md](chat.md));
that client has not been run against the live Anthropic API.

When the page cannot reach Claude - opened outside a Claude viewer, or in a view that does not offer
Claude to the page, such as the shared link for anyone but its owner - the console runs without the
chat, and the chat panel says so and lists the three steps above. The devices, approvals, the
emergency stop and the jobs work without Claude.

## What is sent where

* **The chat's messages** (the instructions, your messages, labmux's tool results) go to Claude through
  the claude.ai viewer, on the account of the person looking at the page.
* **Nothing else leaves the page.** The page loads its files from its own address and asks no other
  address for anything; the viewer's content security policy lets it send requests (fetch, XHR,
  WebSocket) to no address but its own and the viewer's two font hosts. The lab, the console and the
  audit log run inside the tab; the console's requests are answered inside the page.

## What is simulated, and what is not

* Every instrument is simulated: the eleven instruments of the demo bench, with simulated time running
  100 times faster than real time. Nothing can reach real hardware from the page.
* labmux's code is real: its package as it is in this repository, the operator console's page, the
  agent loop, the safety pipeline, approvals, the emergency stop, jobs and saved automations.
* There is no server, no network and no command line. The audit log, the emergency-stop latch, jobs
  and sessions live in memory and are gone on reload; saved automations are kept in the browser's
  storage. Pyodide 0.29.0 brings older versions of pydantic and jsonschema than labmux declares. The
  other differences from an installation are listed in
  [examples/browser/README.md](../examples/browser/README.md).

## Building and testing it

From the repository's top directory, in an environment with labmux installed with the `dev` and `e2e`
extras and Chromium for Playwright (`python -m pip install -e '.[dev,e2e]'`, then
`python -m playwright install chromium`).

Download Pyodide's files (into `examples/browser/runtime/`, each checked against its SHA-256):

```bash
python examples/browser/tools/fetch_runtime.py
```

Build the page, into `examples/browser/site/`:

```bash
python examples/browser/build.py
```

Run the page's tests (they build the page themselves, drive Chromium, and answer for Claude with
stand-ins - no test calls Claude):

```bash
python -m pytest examples/browser/tests -q
```

labmux's own test command, `python -m pytest tests`, does not run them. CI runs them on every push to
`main` and every pull request, in the job `browser-demo` of `.github/workflows/ci.yml`, after
downloading the runtime and building the page. The built site and the downloads are ignored by git.

## Publishing

Every file of the build, with its path as the served path, is published as one claude.ai artifact
that declares the capability `{"sample": {}}`, by hand. The copy at the link above is republished that
way from a build of a pushed commit, so it can lag behind this repository; its `python.json` names the
commit it was built from (`labmux_commit`).

## What has been tried, and what has not

Tried:

* The page in an emulation of the claude.ai artifact viewer (it serves the viewer's own shell code),
  not on claude.ai itself: the page started within seconds and asked no other address for anything,
  and the sign-in worked. For the page's owner the viewer offered Claude to the page; for a visitor who
  may only view, it did not, and the chat panel then showed the three steps above. For a signed-out
  visitor the emulation refused to show a page made of several files at all, so sign in first. The
  chat there was answered by a stand-in for the viewer's Claude.
* A fresh Claude, given the turns the page builds through a file bridge, carried the whole
  demonstration scenario through the page's protocol: all 18 of its replies were one JSON object in
  the right form. The page's way to Claude was not used for this. The leading turn's wording was
  changed afterwards from what those replies showed (the console renders Markdown; there is no
  terminal, saving is the button on a finished job; the calls of one reply run one after another;
  where an approval card appears). The changed wording has not been run with a fresh Claude.
* The page's tests, in Chromium, with a stand-in for Claude: the scripted demonstration scenario, that
  nothing goes to any other address, and the chat panel's message when Claude is not available.
* Reported by the repository's owner on claude.ai: the shared link does not give the chat to another
  person's Claude account or to a signed-out browser window. That is why visitors are sent to make a
  copy of their own.

Not tried:

* The duplicate itself: only a person can make a copy on claude.ai, and the authors have not checked
  that the chat in such a copy answers.
* A real Claude answering the page's chat inside the real claude.ai viewer, driven from the build
  environment. There is no record here of the page's chat being answered by Claude.
* The recorded walkthrough in the [README](../README.md) is not of this page: it shows the installed
  console (`labmux serve`) on the same bench, with Claude's answers reaching it through a bridge made
  for the recording ([demo-runbook.md](demo-runbook.md#the-recorded-walkthrough)).
* Browsers other than Chromium.
