// A stand-in for a host that has window.claude but never answers use(): the page must give up
// after about ten seconds and run without Claude.
(() => {
  window.claude = Object.freeze({ use: () => new Promise(() => {}) });
})();
