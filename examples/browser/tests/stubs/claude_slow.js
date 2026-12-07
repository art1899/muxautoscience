// A stand-in for Claude in a Claude viewer whose reply arrives over time, for the tests of what happens while
// Claude is being asked: window.claude.use("sample") with sample.json(turns, {onText, signal, ...}).
//
// What each call does is window.__claudeStub.plan: a list of steps, each [wait in ms, what happens] - a piece of
// the reply's text (a string, appended to what has arrived), or {fail: {code, message}} (the call is rejected with
// that, as the viewer rejects a call that breaks off).  After the last step the call resolves with the reply
// parsed from the whole text.  A test may set the plan before it sends a message.  An abort (the page's signal)
// rejects the call at once with {code: "cancelled"}, as the viewer does.  Every call is recorded in
// window.__claudeStub.calls ({aborted, finished}).
(() => {
  const record = {
    calls: [],
    plan: [
      [0, '{"say": "PART-ONE '],
      [2500, "PART-TWO "],
      [2500, 'PART-THREE", "calls": []}'],
    ],
  };
  window.__claudeStub = record;

  function json(input, options = {}) {
    const call = { aborted: false, finished: false, tier: options.modelTier || "default" };
    record.calls.push(call);
    const steps = record.plan.slice();
    return new Promise((resolve, reject) => {
      let text = "";
      let timer = null;
      const signal = options.signal;
      const stop = () => {
        clearTimeout(timer);
        call.aborted = true;
        reject({ code: "cancelled", message: "aborted", text });
      };
      if (signal) {
        if (signal.aborted) return stop();
        signal.addEventListener("abort", stop, { once: true });
      }
      const next = () => {
        const step = steps.shift();
        if (!step) {
          call.finished = true;
          if (signal) signal.removeEventListener("abort", stop);
          try {
            resolve(JSON.parse(text));
          } catch {
            reject({ code: "invalid_json", message: "not JSON", text });
          }
          return;
        }
        timer = setTimeout(() => {
          const [, what] = step;
          if (what && typeof what === "object" && what.fail) {
            call.finished = true;
            if (signal) signal.removeEventListener("abort", stop);
            reject({ ...what.fail, text });
            return;
          }
          text += what;
          if (options.onText) options.onText({ text, delta: what });
          next();
        }, step[0]);
      };
      next();
    });
  }

  async function sample(input, options = {}) {
    const value = await json(input, options);
    return { text: JSON.stringify(value), truncated: false, modelTierApplied: options.modelTier || "default" };
  }
  sample.json = json;
  sample.limits = async () => ({ maxPromptBytes: 262144 });

  window.claude = Object.freeze({ use: async (name) => (name === "sample" ? sample : null) });
})();
