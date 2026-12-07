# Demo runbook: automating a bench workflow from the chat

For the person who films. It walks through one scenario on the demo bench
(`examples/demo/lab.yaml`; in a Codespace the same file is `demo/lab.yaml`):

1. A scientist describes a dye dilution series they make by hand. Claude lists the instruments,
   writes the automation as a plan, checks it with a dry run and asks whether to run it.
2. The scientist approves the plan on the approval card. It runs on the simulated bench, and Claude
   reports the absorbance readings.
3. The scientist saves the automation as `dye-dilution-row-a`.
4. Later, the scientist reopens it with **Modify** and asks for a change: the whole row and a shake
   before the read. Claude changes the steps, checks them again and runs them after approval.

Everything on this bench is simulated. Read [What is simulated](#what-is-simulated) before you film.

The nine screenshots under `docs/img/demo/` (`01-...` to `09-...`) come from a rehearsal with a
scripted stand-in for the model, not Claude. Claude's words will differ, and so may its plan: in
[the recorded walkthrough](#the-recorded-walkthrough), where Claude answers, it split the work into
a pipetting part and a reading part, so its step counts and cards differ from the screenshots. The
console's layout, and the way it shows an approval card, a job and a saved automation, are the
same.

## Before you film

### Set up (Codespaces, nothing to install)

1. Add your Anthropic API key as a Codespaces secret named `ANTHROPIC_API_KEY` (GitHub, Settings,
   Codespaces, Secrets; give this repository access to it). Do this before you create the
   Codespace. A Codespace that is already running gets the secret only after a restart.
2. Open <https://codespaces.new/art1899/muxautoscience> and create the Codespace. The first start
   installs labmux (a few minutes).
3. The terminal then prints a sign-in link (`https://<codespace>-8765.app.github.dev/#token=...`).
   Open it (clicking it in the terminal works), type your name (for example "Dr. Rivera") and press **Sign in**. The link carries
   the sign-in code: keep it out of the shot. If you lose the link, run
   `labmux console --print -c demo/lab.yaml`.
4. Check that the model answers, in the Codespace terminal:

   ```
   labmux chat -c demo/lab.yaml -p "What is on the bench?"
   ```

   You should get a short list of the eleven simulated instruments. If you get "credentials" or
   "authentication" instead, the secret is missing: see step 1.

### Set up (on a laptop)

```
pip install -e '.[all]'              # in a checkout of this repository (no package index release yet)
export ANTHROPIC_API_KEY=...         # your key; never put it in a file you commit
mkdir demo && cp examples/demo/lab.yaml demo/lab.yaml
labmux chat -c demo/lab.yaml -p "What is on the bench?"
labmux serve -c demo/lab.yaml --open
```

### Just before you press record

* Do one practice run of the whole scenario, then delete the saved automation it made: in the
  sidebar on the left, under **Saved automations**, point at it and press **Delete**, then **Yes,
  delete**; or remove `demo/automations/dye-dilution-row-a.yaml`. Otherwise **Save** on camera
  reports that the name is taken. (**Replace it** works too, but it is an extra step on camera.)
* Close the practice chats (the x beside each one under **Conversations** in the sidebar, **Close
  this chat**) so the chat starts empty.
* Zoom the browser to 110-125 % so the text can be read on video. Keep the window at least
  1280 pixels wide.
* Press **Lab** in the header to fold the Lab panel on the right (devices, activity, audit log).
  The conversation in the middle, where the plan, the approval card and the readings appear, then
  has the width. **Lab** opens it again.
* The banner says **SIMULATED - no real hardware**, next to the lab's name at the top. Leave it
  in the shot, together with the **EMERGENCY STOP** button at the top right; both stay there
  whatever you scroll.

## The scenario, step by step

Type the sentences exactly as written: they name what the bench has (dye stock, buffer, a 96-well
plate, the plate reader), so the model has nothing to guess. The times are estimates for Claude,
not measurements: labmux's own Claude client has not been run against the live API. The scripted
rehearsal was faster.

### 1. Describe the manual workflow

Type in the message box at the bottom of the conversation (it says "Describe what the bench should
do") and press Enter:

> Every morning I make a two-fold dilution series of our yellow dye by hand: 100 uL buffer into A2
> to A8 of a 96-well plate, 200 uL dye stock into A1, then 100 uL from each well to the next,
> mixing each time. Then I read the absorbance at 450 nm on the plate reader. Can you automate that?

What appears (20-60 s; the model calls several tools):

* Your message on the right. Then the model's tool calls, one line each with a bullet and the
  result on the line under it: `list_devices`, `describe_device` for the liquid handler and the
  plate reader, then `run_protocol(... dry run)` with a green bullet, **ok** at the right and
  `valid - 11 steps, 3 need approval - nothing ran (dry run)` under it.
* **1. Inventory**: the liquid handler and the plate reader. By hand: a person moves the plate
  into the reader's drawer.
* **2. Plan**: about six numbered steps. Declare the labware on the deck, buffer into A2-A8,
  stock into A1, the series along the row, open and close the drawer, read A1-A8.
* **3. Check**: the dry run passed. Nothing has moved yet.
* **4. Ask**: which steps need approval (the pipetting), about 4 simulated minutes (a few seconds
  here), then "Shall I run it?".

![Plan and dry run](img/demo/02-plan-and-dry-run.png)

If the dry run refuses a step, the model says what was refused and checks again (instruction 3).
That is fine on camera. Wait for the question.

### 2. Approve and run

Type:

> Yes, run it.

What appears:

* Within a few seconds, an approval card appears in the conversation, framed, right under the
  `run_protocol` line that waits for it (the line says "Waiting for your approval below - show the
  request", and the header shows `1 waiting for you`). Its title is "... asks to run a protocol of
  11 steps" (the count may differ), with **MODERATE RISK** and **SIMULATED** beside it; then the
  scientist's protocol name and **The whole plan, in order**, one numbered line per step. The
  pipetting lines are flagged "needs approval". Scroll through it slowly for the camera.
* At the end of the card, tick both boxes under "Confirm each of these before approving", then
  press **Approve**. Until both are ticked, Approve stays off and the card says how many are left.
  For a moment after the card appears or moves, Approve also rests (the card says "Approve is
  available in a moment"). That pause is deliberate.
* The card folds to one line: "Approved by *your name* via console at HH:MM. The lab runs it now."
  The `run_protocol` line says `running...`; when the run ends, the job's line under it says
  `done - 100 % - all 11 steps completed` (with **Lab** open, the **Activity** tab shows the job
  too). At 100 times real time it is done in 3-5 seconds.

![Approval card](img/demo/03-approval-card.png)

### 3. The results

What appears (10-30 s after approving):

* A `get_job` line with **done 100 %**, then **6. Report** with a table of A1-A8 at 450 nm and
  600 nm. A450 roughly halves from well to well, from about 1.80 to 0.06 AU. A600 stays near
  0.045 AU (the plate itself).
* **7. Save**: the model points at the **Save as an automation** button on the job's line.

![Results](img/demo/04-results.png)

With the bench's seed the readings are the same on every run (rehearsal: A1 1.796, A2 0.921,
A3 0.491, A4 0.265, A5 0.152, A6 0.101, A7 0.077, A8 0.061 AU at 450 nm).

### 4. Save it under a name

* Press **Save as an automation** on the finished job: in the conversation it is on the job's
  line under the `run_protocol` call (the Lab panel's **Activity** tab has the same button).
* A dialog **Save as an automation** opens over the page. Name: replace the suggested name with
  `dye-dilution-row-a`. Description (optional): `Two-fold dye series in A1-A8, read at 450/600 nm`.
  Press **Save**.
* In the sidebar on the left, **Saved automations** now lists it: 11 steps, the two devices, when
  and by whom. Point at it to show **Run again**, **Modify** and **Delete**. The file is
  `demo/automations/dye-dilution-row-a.yaml` next to `lab.yaml`. You can show it in the
  Codespace's editor.

![Save dialog](img/demo/05-save-dialog.png)
![Saved automations](img/demo/06-saved.png)

### 5. Later: reopen it and ask for a change

* Press **New chat** at the top of the sidebar (a fresh conversation shows that the steps come
  from the saved file, not from the model's memory).
* Under **Saved automations** in the sidebar, point at `dye-dilution-row-a` and press **Modify**.
  The message box now starts with `Change the saved automation "dye-dilution-row-a": `, and the
  saved steps are attached (the chip "attached: dye-dilution-row-a, 11 steps" above the text; once
  sent, your message shows them folded as "saved steps (11)"). Finish the sentence:

> run the series over the whole row, A1 to A12, and shake the plate for 1 minute before reading.

What appears (20-60 s): the model says what is different from the saved version (A1-A12, a
shake in the reader for 1 min, the read over A1-A12) and that everything else is kept. Then it
runs a new dry run (**ok**) and asks again.

![Change and dry run](img/demo/07-change-and-dry-run.png)

### 6. Approve and run the changed version

Type `Yes, run it.`, then, on the new card in the conversation ("... a protocol of 12 steps",
with the shaking line), tick both boxes and press **Approve**. The run takes about 5 seconds: the simulated minute of shaking is under a second.
The report shows A1-A12. A450 halves down to about 0.05 AU by A9, then stays at the plate's own
absorbance (A9-A12 are 1:256 to 1:2048, below what the reader can tell from an empty well). The
model may offer to save this version too: a new name, or **Replace it**.

![Results of the changed version](img/demo/09-results-changed.png)

## Why the change is "whole row plus shake" and not another dilution factor

The simulated plate reader does not see what the liquid handler pipetted. Every plate it reads
looks like a two-fold series along each row. A three-fold series would still read as two-fold,
and the table on screen would contradict the plan. Twelve wells instead of eight, and a shake
step, are changes the readings do not contradict. If the scientist on camera asks for another
dilution factor anyway, the run works, but the numbers will not follow it. Do not show that
table, or say so in the voice-over.

## What can go wrong on camera, and what to do

| What you see | What to do |
| --- | --- |
| The chat says it is unavailable, or the model's turn ends with an authentication error | `ANTHROPIC_API_KEY` is not set for the console. Add the secret, then restart the Codespace, or stop the console (`pkill -INT -f 'labmux serve'`) and run `bash .devcontainer/start-demo.sh`. |
| The model asks you to type "approve" or "yes" for each step | Answer "Run it; I will approve the card." Approval only happens on the card. |
| The model shakes on the heater-shaker instead of in the reader | That is a valid plan, but a person must move the plate and the clamp must be locked. Say "shake it in the plate reader instead". |
| The dry run refuses a step | The model should change the plan and check again by itself. If it does not, say "fix that and check again". |
| No approval card appears | Scroll the conversation to the `run_protocol` line, or press `1 waiting for you` in the header, which jumps to the card. A request the page cannot place is under **Waiting for your decision**, just above the message box. The card expires after about 5 minutes; then ask again. |
| You pressed **Deny** by mistake | The run did not start. Type "Please run it again" and approve the new card. |
| **Save** says the name is taken | A practice run saved it. Press **Replace it**, or delete the old one first (see "Just before you press record"). |
| **Modify** or **Run again** is greyed out | The chat is not available (no model). See the first row. |
| The page says "reconnecting" | The Codespace dropped the connection for a moment. It comes back by itself and shows the current state. |
| Anything looks wrong during a run | **EMERGENCY STOP** (top right, or the keyboard shortcut shown beside it) stops everything. Only a person can reset it, with a note. |

## What is simulated

Say this plainly in the video or its description:

* Every instrument on this bench is simulated. No liquid moves, no plate is read, nothing is
  heated or shaken. The banner says **SIMULATED - no real hardware**, and every step on the
  approval card is marked [SIMULATED].
* The numbers come from the simulators' models. The plate reader's model gives every plate a
  two-fold dilution series along each row, plus the plate's own absorbance and a little seeded
  noise. It does not depend on what the liquid handler did: the simulated instruments do not
  share samples.
* Times are 100 times faster than real time (`simulation.time_scale: 100`). A run of 4 simulated
  minutes takes a few seconds.
* The safety checks, the dry run, the approval card, the audit log, the emergency stop and the
  saved automation files are the real labmux code, the same code that would drive real
  instruments.
* The model's words will differ from the screenshots here. The rehearsal used a scripted
  stand-in for the model (`examples/demo/script.py`), not Claude. In
  [the recorded walkthrough](#the-recorded-walkthrough) Claude wrote the answers, but through a
  bridge made for that recording: labmux's own client for the Claude API (`labmux.agent.anthropic`,
  which the set-up above uses with `ANTHROPIC_API_KEY`) has not been run against the live API by
  anyone. Nor has a Codespace: the Codespaces steps follow the repository's `.devcontainer`, but
  they have not been tried on GitHub.

## The recorded walkthrough

[`img/demo/walkthrough.mp4`](img/demo/walkthrough.mp4) (1280 x 816 including the caption bar under
the picture, 5 min 5 s, no sound) shows the scenario above in the real operator console on the
demo bench, with Claude writing the model's answers. The header with the **SIMULATED - no real
hardware** banner and the **EMERGENCY STOP** button, and the Lab panel with the devices on the
right, are in the picture throughout. The caption bar names the current step and says, the whole
time: "Answers written live by Claude through a bridge (not labmux's own API client). Simulated
instruments; waiting cut." The ten steps:

1. **The scientist describes the manual workflow** - the first sentence of the scenario above.
2. **Claude lists the instruments, plans, and checks the plan with a dry run.** The bench has
   nothing that moves a plate, so Claude splits the work into a pipetting part (8 steps, one
   approval) and a reading part (2 steps, none), with a hand-off in between: a person moves the
   plate into the reader's drawer. Both parts pass the dry run, and Claude asks.
3. **Approval on the card - nothing runs before it.** The scientist says to start the pipetting
   part, ticks the card's checks and approves. The part runs, and Claude asks for the plate to be
   moved into the reader.
4. **The plate is carried over by hand; Claude reads it and reports.** Told that the plate is in
   the drawer, Claude runs the reading part and reports A1-A8 at 450 nm in a table. It says that
   the simulated reader returns a dilution curve whatever was pipetted, so the reading does not
   check the pipetting.
5. **Saved under a name**: the pipetting job is saved as `dye-dilution-row-a`.
6. **Reopened: Modify hands the saved steps back to the chat.** In a new chat, the scientist asks
   for the series over the whole row, A1 to A12.
7. **Claude changes the steps and checks them again.** It notices that the plate of the last run
   is in the reader, so slot 4 needs a fresh plate, and that the buffer tube would run short (the
   last run took 700 uL from tube A2). It asks, and takes the buffer from tube A3 when told to.
8. **An approval nobody answers expires - nothing runs.** The person recording did not answer the
   approval request within its 5 minutes. labmux withdrew it and nothing ran; Claude reported
   that and asked whether to run it. This was not planned; it was kept in the recording.
9. **Asked again and approved - now it runs.** Claude reports the run of the 12-well series.
10. **A shake step and the reading, added in plain words.** The scientist asks for one minute of
    shaking at 600 rpm and a read of A1-A12 at 450 nm; Claude runs both on the plate reader and
    reports the readings.

[`img/demo/walkthrough.gif`](img/demo/walkthrough.gif), for the README, is the first five steps
only, 640 pixels wide, at three times the speed (48 s).
[`img/demo/walkthrough-poster.png`](img/demo/walkthrough-poster.png) is a frame from just before
step 5: the end of Claude's report and its offer to save.

What is real and what is not:

* Claude wrote every answer of the model live. A separate Claude session was handed each of the
  fifteen model calls - labmux's own system prompt with the bench's instructions, the eleven
  tools, the scientist's messages and every tool result - through a small file bridge (a model
  backend that writes each call to a file and waits for the reply), and wrote each reply without
  knowing the scenario.
* labmux's own client for the Claude API (`labmux.agent.anthropic`) was not involved, and it has
  still not been run against the live API by anyone. The bridge is not part of this repository.
* The scientist's messages were typed by the person making the recording, following the scenario
  above and answering Claude's questions as they came. They are not word for word the sentences
  above.
* The time Claude took to answer, and other waiting, is cut out of the video.
* Every instrument is simulated, at 100 times real time. The console, the safety pipeline, the dry
  run, the approval card and its expiry, the jobs and the saved file are the real labmux code.
* Added for the recording, not by the console: the round pointer (a headless browser shows none),
  a page zoom of 1.15 so that the text can be read at 1280 x 720, and the caption bar, which ffmpeg
  adds under the picture afterwards.

How it was made: the console ran on a copy of the demo bench with the bridge as its model backend.
A script played the scientist in headless Chromium (Playwright), one move at a time, and noted
when the console was waiting for the model; ffmpeg then cut that waiting out and added the caption
bar, with the pointer, zoom and caption code of `examples/demo/record.py`.

### The scripted version

The earlier recording, with the scripted stand-in for the model (`examples/demo/script.py`) in
place of Claude and seven captioned steps, can still be made by anyone, with no model and no API
key (Playwright with Chromium, and ffmpeg with the drawtext filter):

```
.venv/bin/python examples/demo/record.py
```

It writes `walkthrough.mp4`, `walkthrough.gif` and `walkthrough-poster.png` to a directory of its
own, beside its scratch directory: by default the scratch files (the lab's copy, the raw video) go
to `/tmp/labmux-demo-recording` (`--work`) and the three files to `/tmp/labmux-demo-recording-out`
(`--out` puts them elsewhere). It does not write over the published files under `docs/img/demo/`
unless `--out` names that directory. Its caption bar says "Scripted stand-in for the model (not
Claude). Every instrument is simulated." It prints when each step begins. The readings are the
same on every run; the job numbers and the clock times differ.

## Rehearse it yourself (no API key needed)

```
.venv/bin/python examples/demo/rehearse.py --headed
```

This plays the whole scenario through the real console in Chromium, with the scripted stand-in
for the model. It saves a screenshot of each stage to `docs/img/demo/` and prints how long each
stage took. It needs the `web` extra and Playwright with Chromium (`pip install playwright &&
python -m playwright install chromium`). The steps it runs are in `examples/demo/scenario.py`.
