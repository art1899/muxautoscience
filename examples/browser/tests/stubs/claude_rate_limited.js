// A stand-in for a Claude viewer in which every call to Claude is rejected with "rate_limited"
// (the page must explain it and must not ask again by itself).  Calls are counted in window.__claudeStub.
(() => {
  const record = { calls: [] };
  window.__claudeStub = record;
  async function json(input, options = {}) {
    record.calls.push({ input, options: { ...options, onText: typeof options.onText, signal: Boolean(options.signal) } });
    await new Promise((resolve) => setTimeout(resolve, 50));
    throw { code: "rate_limited", message: "Too many requests." };
  }
  async function sample(input, options = {}) {
    return json(input, options);
  }
  sample.json = json;
  sample.limits = async () => ({ maxPromptBytes: 262144 });
  window.claude = Object.freeze({ use: async (name) => (name === "sample" ? sample : null) });
})();
