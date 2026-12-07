// A stand-in for a viewer that offers no Claude to this page: claude.use("sample") resolves null.
(() => {
  window.claude = Object.freeze({ use: async () => null });
})();
