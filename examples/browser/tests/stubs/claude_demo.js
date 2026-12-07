// A stand-in for Claude in a Claude viewer, for the tests: window.claude.use("sample").
//
// It follows the page's JSON protocol ({"say", "calls"}) through the scripted
// demonstration scenario (labmux's examples/demo/script.py and scenario.py): inventory,
// plan, dry run, question; after "Yes, run it." the run, get_job and a report
// of the readings - read from the tool results it is sent, never made up; and
// in a new chat, Modify of the saved automation: the change, the dry run, the
// run and the report.  Like the real thing it is memoryless: every decision is
// taken from the turns of the call.  Every call is recorded in
// window.__claudeStub.calls for the tests.
//
// The same replies play the Claude API for the API-key way (tests/claude_api_stand_in.py): there this
// file is loaded into a separate helper page with window.__claudeStubDecideOnly set, and it then only
// offers its decisions as window.__claudeDemoDecide(turns) - no window.claude.
(() => {
  const PROTOCOL_NAME = "Dye dilution series, row A";
  const SECOND_NAME = "Dye dilution series, row A, 12 wells, shaken";
  const DECK = [
    ["1", "tiprack_96_300ul"],
    ["2", "tiprack_96_20ul"],
    ["3", "tuberack_24_1500ul"],
    ["4", "plate_96_flat_360ul"],
    ["5", "plate_96_pcr_200ul"],
  ];
  const wells = (count) => Array.from({ length: count }, (_, i) => "A" + (i + 1));
  function series(count) {
    const row = wells(count);
    return [
      ...DECK.map(([slot, labware]) => ({
        device: "liquid_handler",
        command: "load_labware",
        params: { slot, labware_type: labware },
        label: "declare slot " + slot,
      })),
      {
        device: "liquid_handler",
        command: "transfer",
        params: { source_slot: "3", source_wells: Array(count - 1).fill("A2"), dest_slot: "4", dest_wells: row.slice(1), volume_ul: 100, new_tip: "once" },
        label: "100 uL buffer into A2-A" + count,
      },
      {
        device: "liquid_handler",
        command: "transfer",
        params: { source_slot: "3", source_wells: ["A1"], dest_slot: "4", dest_wells: ["A1"], volume_ul: 200 },
        label: "200 uL dye stock into A1",
      },
      {
        device: "liquid_handler",
        command: "transfer",
        params: { source_slot: "4", source_wells: row.slice(0, -1), dest_slot: "4", dest_wells: row.slice(1), volume_ul: 100, mix_after_count: 3 },
        label: "two-fold series: 100 uL along the row, mixed 3 times",
      },
      { device: "plate_reader", command: "open_door", label: "open the reader's drawer" },
      { device: "plate_reader", command: "close_door", label: "close the drawer" },
    ];
  }
  const read = (count) => ({
    device: "plate_reader",
    command: "read_absorbance",
    params: { wavelengths_nm: [450, 600], wells: wells(count) },
    label: "absorbance at 450 nm (dye) and 600 nm (background)",
  });
  const firstSteps = () => [...series(8), read(8)];
  const secondSteps = () => [
    ...series(12),
    { device: "plate_reader", command: "start_shaking", params: { speed_rpm: 600, duration_s: 60 }, label: "shake 1 min at 600 rpm" },
    read(12),
  ];

  const PERSON = "THE PERSON WRITES (in the console's chat):\n";
  const NOTE = "NOTE FROM THE CONSOLE";
  const RESULTS = "TOOL RESULTS";

  function lastPerson(text) {
    const at = text.lastIndexOf(PERSON);
    if (at < 0) return null;
    let rest = text.slice(at + PERSON.length);
    for (const marker of ["\n\n" + NOTE, "\n\n" + RESULTS, '\n\n(Reply with one JSON object']) {
      const cut = rest.indexOf(marker);
      if (cut >= 0) rest = rest.slice(0, cut);
    }
    return rest;
  }

  function results(text) {
    const out = [];
    const pattern = /^(\d+)\. ([A-Za-z_]+) \((ok|ERROR)\): (.*)$/gm;
    let found;
    while ((found = pattern.exec(text))) {
      let data = null;
      try {
        data = JSON.parse(found[4]);
      } catch {
        data = null;
      }
      out.push({ tool: found[2], ok: found[3] === "ok", data });
    }
    return out;
  }

  function table(job) {
    let readings = [];
    for (const step of job.steps || []) {
      const result = step.result || {};
      if (step.command === "read_absorbance" && Array.isArray(result.readings)) readings = result.readings;
    }
    if (!readings.length) return "(no absorbance reading in this job)";
    const by = {};
    for (const r of readings) by[Number(r.wavelength_nm)] = r.absorbance_au;
    const a450 = by[450] || {};
    const a600 = by[600] || {};
    const lines = ["Well   A450 (AU)   A600 (AU)   dilution"];
    Object.keys(a450).forEach((well, index) => {
      lines.push(
        well.padEnd(6) + " " + Number(a450[well]).toFixed(3).padStart(9) + "   " + Number(a600[well]).toFixed(3).padStart(9) + "   1:" + 2 ** index,
      );
    });
    return lines.join("\n");
  }

  function ask(plan, count, minutes) {
    if (!plan || !plan.valid) {
      return { say: "3. Check. The dry run refused the plan:\n" + JSON.stringify(plan).slice(0, 1500) + "\nI will not run it. Tell me what to change.", calls: [] };
    }
    const approvals = (plan.steps || []).filter((step) => step.needs_approval).length;
    return {
      say:
        "3. Check. The dry run passed: all " + count + " steps are within the instruments' limits and every slot is declared. Nothing has moved yet.\n\n" +
        "4. Ask. " + approvals + " pipetting steps need your approval; labmux will show you the whole plan once, on an approval card, before anything runs. " +
        "The run takes about " + minutes + " simulated minutes (a few seconds on this bench). Shall I run it?",
      calls: [],
    };
  }

  function decide(turns) {
    const first = turns[0].content;
    if (!first.includes("You operate laboratory equipment in 'Demo bench'") || !first.includes("When a person describes a workflow") || !first.includes("- run_protocol:")) {
      return { say: "STUB: the leading turn lacks labmux's system prompt, the bench's instructions or the tools.", calls: [] };
    }
    const assistants = turns.filter((t) => t.role === "assistant").map((t) => JSON.parse(t.content));
    const lastAssistant = assistants[assistants.length - 1];
    const last = turns[turns.length - 1].content;
    const person = lastPerson(last);
    if (person !== null && !last.slice(last.lastIndexOf(PERSON)).includes(RESULTS)) {
      if (person.includes("Change the saved automation")) {
        const fence = /```json\n([\s\S]*?)\n```/.exec(person);
        let saved = null;
        try {
          saved = fence ? JSON.parse(fence[1]) : null;
        } catch {
          saved = null;
        }
        if (saved && !Array.isArray(saved)) saved = saved.steps;
        if (!Array.isArray(saved)) return { say: "I see no saved automation in your message. Use Modify on a saved automation.", calls: [] };
        if (JSON.stringify(saved) !== JSON.stringify(firstSteps())) {
          return { say: "STUB: these saved steps are not the ones this stand-in knows.", calls: [] };
        }
        return {
          say:
            "Saved automation received (" + saved.length + " steps). What changes:\n" +
            "  - the series runs over the whole row, A1-A12 (buffer into A2-A12, 11 transfers along the row) instead of A1-A8;\n" +
            "  - new step before the read: shake the plate in the reader for 1 min at 600 rpm;\n" +
            "  - the read covers A1-A12.\nEverything else is as saved.\n\n3. Check. Validating the changed plan with a dry run.",
          calls: [{ tool: "run_protocol", args: { name: SECOND_NAME, steps: secondSteps(), dry_run: true } }],
        };
      }
      if (/^\s*yes/i.test(person)) {
        const dry = [...assistants].reverse().flatMap((a) => a.calls).find((c) => c.tool === "run_protocol" && c.args.dry_run);
        if (!dry) return { say: "There is no checked plan to run yet.", calls: [] };
        return {
          say: "5. Run. Starting it; approve the plan on the card when it appears.",
          calls: [{ tool: "run_protocol", args: { name: dry.args.name, steps: dry.args.steps } }],
        };
      }
      if (person.includes("dilution series")) return { say: "", calls: [{ tool: "list_devices", args: {} }] };
      return { say: "I am the test stand-in for Claude; I only know the demonstration's script.", calls: [] };
    }
    const got = results(last);
    if (!lastAssistant || !got.length) return { say: "STUB: nothing to answer.", calls: [] };
    const tool = lastAssistant.calls[0] && lastAssistant.calls[0].tool;
    const data = got[got.length - 1].data || {};
    if (tool === "list_devices") {
      return {
        say: "",
        calls: [
          { tool: "describe_device", args: { device_id: "liquid_handler" } },
          { tool: "describe_device", args: { device_id: "plate_reader" } },
        ],
      };
    }
    if (tool === "describe_device") {
      return {
        say:
          "1. Inventory. This needs the liquid handler (deck: tips in slots 1 and 2, dye stock in A1 and buffer in A2 of the tube rack in slot 3, an empty assay plate in slot 4) and the plate reader. By hand: carry the plate from the liquid handler into the reader's drawer when it opens.\n\n" +
          "2. Plan.\n  1. Declare the labware on the deck, slots 1 to 5.\n  2. 100 uL buffer (rack A2) into wells A2-A8, one tip.\n  3. 200 uL dye stock (rack A1) into A1.\n" +
          "  4. Two-fold series: 100 uL from A1 to A2 ... A7 to A8, mixing 3 times.\n  5. Open the reader's drawer (you put the plate in), close it.\n  6. Read absorbance of A1-A8 at 450 nm and 600 nm.\n\n3. Check. Validating with a dry run.",
        calls: [{ tool: "run_protocol", args: { name: PROTOCOL_NAME, steps: firstSteps(), dry_run: true } }],
      };
    }
    if (tool === "run_protocol" && lastAssistant.calls[0].args.dry_run) {
      const second = lastAssistant.calls[0].args.name === SECOND_NAME;
      return ask(data, (second ? secondSteps() : firstSteps()).length, second ? 7 : 4);
    }
    if (tool === "run_protocol" || (tool === "get_job" && !data.finished)) {
      if (!data.job_id) return { say: "The run was not started: " + JSON.stringify(data).slice(0, 800), calls: [] };
      return {
        say: data.finished ? "5. Run. Job " + data.job_id + " has finished; fetching its results.\n" : "5. Run. Job " + data.job_id + " is " + (data.status || "under way") + "; I am following it.\n",
        calls: [{ tool: "get_job", args: { job_id: data.job_id, wait_s: 30 } }],
      };
    }
    if (tool === "get_job") {
      if (data.status !== "succeeded") return { say: "6. Report. The job ended as " + data.status + ". I will not try again on my own.", calls: [] };
      const second = data.title === SECOND_NAME || JSON.stringify(data).includes(SECOND_NAME);
      return {
        say:
          "6. Report. All " + (data.steps || []).length + " steps finished. Absorbance of row A:\n\n" + table(data) +
          "\n\nA450 roughly halves from well to well, as a two-fold series should. All values are simulated.\n\n" +
          (second
            ? "7. Save. Press Save on this job to keep this version too (a new name, or replace the old one)."
            : "7. Save. If you want to reuse this, press Save on the job and give it a name; Run again and Modify hand it back to me."),
        calls: [],
      };
    }
    return { say: "STUB: no rule for " + tool, calls: [] };
  }

  if (window.__claudeStubDecideOnly) {
    window.__claudeDemoDecide = decide;
    return;
  }

  const record = { calls: [] };
  window.__claudeStub = record;
  const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  async function json(input, options = {}) {
    record.calls.push({ input, options: { ...options, onText: typeof options.onText, signal: Boolean(options.signal) } });
    const turns = typeof input === "string" ? [{ role: "user", content: input }] : input;
    if (turns[0].role !== "user" || turns[turns.length - 1].role !== "user") throw { code: "invalid_request", message: "turns must start and end on user" };
    const bytes = new TextEncoder().encode(turns.map((t) => t.content).join("")).length;
    if (bytes > 262144) throw { code: "prompt_too_large", message: "too large" };
    const value = decide(turns);
    const raw = JSON.stringify(value);
    let shown = "";
    for (let cut = 40; ; cut += 60) {
      await pause(15);
      if (options.signal && options.signal.aborted) throw { code: "cancelled", message: "aborted", text: shown };
      const text = raw.slice(0, Math.min(cut, raw.length));
      if (text.length > shown.length && options.onText) options.onText({ text, delta: text.slice(shown.length) });
      shown = text;
      if (cut >= raw.length) break;
    }
    return value;
  }

  async function sample(input, options = {}) {
    const value = await json(input, options);
    return { text: JSON.stringify(value), truncated: false, modelTierApplied: options.modelTier || "default" };
  }
  sample.json = json;
  sample.limits = async () => ({ maxPromptBytes: 262144 });

  window.claude = Object.freeze({ use: async (name) => (name === "sample" ? sample : null) });
})();
