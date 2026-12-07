// A STAND-IN for the Claude API's Messages endpoint that streams OVER TIME, for the browser tests.
//
// THE REAL API IS NOT CALLED.  This init script replaces window.fetch before the page's own scripts run
// (bridge.js keeps the fetch it finds as its "real" one) and answers every request to https://api.anthropic.com/
// inside the page: nothing reaches the network (the tests' guard on https://api.anthropic.com/** would fail the
// test if anything did).  It exists because a Playwright route (claude_api_stand_in.py) delivers a body in one
// piece; this one feeds a ReadableStream from timers, for what happens WHILE a reply arrives: the text shown as it
// comes, Stop in the middle, a connection that drops, an error event inside the stream.
//
// The events are written from the Claude API documentation (the claude-api skill: typescript/claude-api/
// streaming.md "Raw SSE Format"; shared/error-codes.md for the error body and "Errors in a stream"), not from a
// recording of the real service.  Standing in front of the browser's network stack, it does not test CORS or
// the headers a browser adds.
//
// A test sets window.__apiStandIn.plan = (call, number) => one of
//   {events: [[delayMs, text], ...], end: "close" | "drop" | "hang"}  - a streamed 200 response
//   {status, json, headers}                                          - an error response
// window.__apiStandIn.calls records each request: {url, body, headers, aborted}.
(() => {
  "use strict";
  const API = "https://api.anthropic.com/";
  const before = window.fetch.bind(window);
  const encoder = new TextEncoder();

  const sse = (event, data) => "event: " + event + "\ndata: " + JSON.stringify(data) + "\n\n";

  /** A streamed message: message_start, optionally a thinking block, then the text in pieces ([delayMs, text]). */
  function textEvents(model, pieces, stop, options = {}) {
    const message = {
      id: "msg_standin_stream",
      type: "message",
      role: "assistant",
      model,
      content: [],
      stop_reason: null,
      stop_sequence: null,
      usage: { input_tokens: 10, cache_creation_input_tokens: 0, cache_read_input_tokens: 0, output_tokens: 1 },
    };
    const out = [[0, sse("message_start", { type: "message_start", message })]];
    let index = 0;
    if (options.thinking) {
      // Adaptive thinking with the default display ("omitted"): an empty thinking block with its signature.
      out.push([0, sse("content_block_start", { type: "content_block_start", index, content_block: { type: "thinking", thinking: "", signature: "" } })]);
      out.push([0, sse("content_block_delta", { type: "content_block_delta", index, delta: { type: "signature_delta", signature: "standin" } })]);
      out.push([0, sse("content_block_stop", { type: "content_block_stop", index })]);
      index += 1;
    }
    out.push([0, sse("content_block_start", { type: "content_block_start", index, content_block: { type: "text", text: "" } })]);
    for (const [delay, text] of pieces) {
      out.push([delay, sse("content_block_delta", { type: "content_block_delta", index, delta: { type: "text_delta", text } })]);
    }
    if (stop === null) return out; // the message goes no further (a drop, an error event or a hang follows)
    out.push([0, sse("content_block_stop", { type: "content_block_stop", index })]);
    out.push([0, sse("message_delta", { type: "message_delta", delta: { stop_reason: stop, stop_sequence: null }, usage: { output_tokens: 5 } })]);
    out.push([0, sse("message_stop", { type: "message_stop" })]);
    return out;
  }

  /** An error event inside a stream: the error body of the API, as the documentation shows it. */
  function errorEvent(type, message) {
    return sse("error", { type: "error", error: { type, message }, request_id: "req_standin_stream" });
  }

  const standIn = { calls: [], plan: null, sse, textEvents, errorEvent };
  window.__apiStandIn = standIn;

  window.fetch = function fetch(input, init) {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : String(input && input.url);
    if (!url.startsWith(API)) return before(input, init);
    const options = init || {};
    const call = {
      url,
      body: JSON.parse(String(options.body)),
      headers: Object.fromEntries(new Headers(options.headers || {})),
      redirect: options.redirect || "follow",
      aborted: false,
    };
    standIn.calls.push(call);
    const plan = standIn.plan ? standIn.plan(call, standIn.calls.length) : { status: 500, json: {} };
    const signal = options.signal;
    if (signal && signal.aborted) return Promise.reject(new DOMException("The request was aborted.", "AbortError"));
    if (plan.status && plan.status !== 200) {
      const headers = { "content-type": "application/json", "request-id": "req_standin_stream", ...(plan.headers || {}) };
      return Promise.resolve(new Response(JSON.stringify(plan.json), { status: plan.status, headers }));
    }
    let timer = null;
    const body = new ReadableStream({
      start(controller) {
        let next = 0;
        const step = () => {
          if (next >= plan.events.length) {
            if (plan.end === "drop") controller.error(new TypeError("network error"));
            else if (plan.end !== "hang") controller.close();
            return;
          }
          const [delay, text] = plan.events[next];
          next += 1;
          timer = setTimeout(() => {
            controller.enqueue(encoder.encode(text));
            step();
          }, delay);
        };
        step();
        if (signal) {
          signal.addEventListener("abort", () => {
            call.aborted = true;
            clearTimeout(timer);
            try {
              controller.error(new DOMException("The request was aborted.", "AbortError"));
            } catch {
              // already closed
            }
          });
        }
      },
    });
    const headers = { "content-type": "text/event-stream", "cache-control": "no-cache", "request-id": "req_standin_stream" };
    return Promise.resolve(new Response(body, { status: 200, headers }));
  };
})();
