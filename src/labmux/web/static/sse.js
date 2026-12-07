// A server-sent-events reader on top of fetch().
//
// The browser's EventSource cannot do three things the console needs: it
// delivers only the event types somebody registered for (the console must
// treat unknown types as "something changed"), it cannot tell a refused
// session (401: show the sign-in form) from a network failure, and it cannot
// notice a connection that went quiet without closing.  This reader parses the
// stream itself, reports how it ended, and gives up on a stream that has been
// silent for longer than `idleMs` (the server sends a keep-alive comment every
// 15 s, so silence means the connection is gone).

export class EventStream {
  /**
   * @param {string} url
   * @param {object} handlers
   *   onOpen(): the server accepted the stream.
   *   onEvent({type, id, data}): one event; data is parsed JSON (or null).
   *   onEnd({status, reason}): the stream ended; status is the HTTP status
   *     (0 for a network failure or a silent connection), reason a word.
   * @param {number} idleMs
   */
  constructor(url, handlers, idleMs = 45000) {
    this.url = url;
    this.handlers = handlers;
    this.idleMs = idleMs;
    this.controller = null;
    this.idleTimer = null;
    this.stopped = false;
  }

  start() {
    this.stopped = false;
    this.controller = new AbortController();
    this.run(this.controller).catch(() => {});
  }

  stop() {
    this.stopped = true;
    clearTimeout(this.idleTimer);
    if (this.controller) this.controller.abort();
  }

  touch(controller) {
    clearTimeout(this.idleTimer);
    this.idleTimer = setTimeout(() => {
      this.ended = "silent";
      controller.abort();
    }, this.idleMs);
  }

  async run(controller) {
    let status = 0;
    let reason = "network";
    this.ended = "";
    try {
      this.touch(controller);
      const response = await fetch(this.url, {
        headers: { Accept: "text/event-stream" },
        cache: "no-store",
        signal: controller.signal,
      });
      status = response.status;
      if (!response.ok || !response.body) {
        reason = "refused";
        return;
      }
      this.handlers.onOpen?.();
      const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
      let buffer = "";
      let event = { type: "", id: null, data: [] };
      for (;;) {
        const { value, done } = await reader.read();
        if (done) {
          reason = "closed";
          break;
        }
        this.touch(controller);
        buffer += value;
        let cut;
        while ((cut = buffer.search(/\r\n|\r|\n/)) >= 0) {
          const line = buffer.slice(0, cut);
          buffer = buffer.slice(cut + (buffer.startsWith("\r\n", cut) ? 2 : 1));
          if (line === "") {
            if (event.data.length) this.dispatch(event);
            event = { type: "", id: null, data: [] };
            continue;
          }
          if (line.startsWith(":")) continue; // a keep-alive comment
          const colon = line.indexOf(":");
          const field = colon < 0 ? line : line.slice(0, colon);
          let rest = colon < 0 ? "" : line.slice(colon + 1);
          if (rest.startsWith(" ")) rest = rest.slice(1);
          if (field === "event") event.type = rest;
          else if (field === "data") event.data.push(rest);
          else if (field === "id") event.id = rest;
        }
      }
    } catch {
      reason = this.ended || (this.stopped ? "stopped" : "network");
      if (this.ended) status = 0;
    } finally {
      clearTimeout(this.idleTimer);
      if (!this.stopped) this.handlers.onEnd?.({ status, reason });
    }
  }

  dispatch(event) {
    let data = null;
    try {
      data = JSON.parse(event.data.join("\n"));
    } catch {
      data = null;
    }
    try {
      this.handlers.onEvent?.({ type: event.type || "message", id: event.id, data });
    } catch (error) {
      // A rendering bug must not end the stream; it is reported on the console.
      setTimeout(() => {
        throw error;
      });
    }
  }
}
