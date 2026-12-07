// The operator console's page.
//
// One person, often with one hand on an instrument, reads this page to learn
// what the lab is doing, decides on what was asked, and stops things.  So the
// page is built around three rules:
//
// * It never claims what it has not been told.  What it shows comes from the
//   lab's own answers and events; while its event stream is down it says that
//   it is not showing the current state.
// * Everything from the lab, a model, a device or a configuration file is
//   untrusted text and goes through dom.js, which can only make text.
// * The emergency stop is one press (click, tap, Enter, or Ctrl+Shift+S) with
//   no confirmation, and it is never disabled; resetting it is deliberate (a
//   note and an acknowledgement).
//
// The decisions themselves are enforced by the server (checks, the 1.5 s rule
// for high risk, digests); the page mirrors those rules so that a person sees
// why Approve is not yet available.
//
// An approval card shows what will run and nothing that only looks like it:
// every string on it goes through visible() (no character that reorders or
// hides text), parameter values are shown exactly (exactText), and which
// steps are flagged comes from the request's data, never from reading the
// text of a line - text that a requester partly writes.

import {
  UNSAFE_MARK,
  clipText,
  clock,
  countdown,
  duration,
  errorText,
  exactText,
  h,
  icon,
  longText,
  prettyJson,
  put,
  riskWords,
  unitText,
  unsafeTexts,
  valueText,
  visible,
} from "./dom.js";
import { EventStream } from "./sse.js";

const $ = (id) => document.getElementById(id);
const NAME_KEY = "labmux.operator";
// Codes of outcomes the agent writes itself (never for a job of the lab), in the terminal chat's
// words (labmux.chat): "not run" for calls it did not hand to the lab; "no result" for calls whose
// answer it does not have - they may have been made, and the message says what is known.
const NOT_RUN_CODES = new Set(["skipped", "limit_reached", "not_run", "duplicate_call_id"]);
const NO_RESULT_CODES = new Set(["interrupted", "internal_error"]);
// Two keys of a tool result, in the words the terminal chat uses for them (labmux.chat).
const REPLAYED_TEXT = "replayed: this request id was used before, so the lab answered with that job and started nothing new";
const DUPLICATE_TEXT =
  "already waiting: an identical request of this conversation is still waiting, so the lab answered with that job and started nothing new";
// What closing a lab means for the instruments (labmux.cli and labmux.chat say the same).
const LAB_STOPPED_TEXT =
  "The lab was closed: its jobs were cancelled and NO DEVICE WAS STOPPED by closing - instruments that were running may still be running. This page no longer controls them.";
const ACTIVE_JOB = new Set(["pending_approval", "queued", "running", "pending", "cancelling", "waiting"]);
const RESOLVED_CARD_MS = 6000;
// Approve counts only when its button has been where it is on the screen for this long.
// Whoever asks can time what moves the page (withdrawing a request makes its card leave six
// seconds later, a new one makes the page scroll to it): a press meant for one request
// must not land on the button of another that has just slid under the pointer.
const APPROVE_SETTLE_MS = 700;
const READ_EVERY_MS = 2000;
const MAX_JOBS_SHOWN = 30;
const MAX_AUDIT_SHOWN = 30;

const state = {
  session: null,
  signedIn: false,
  connection: "connecting",
  events: null,
  reconnectDelay: 1000,
  reconnectTimer: null,
  labDevices: [],
  deviceStates: {},
  deviceRows: new Map(),
  deviceInfo: new Map(),
  openDevice: null,
  readTimer: null,
  jobs: new Map(),
  cards: new Map(),
  approvalsLoading: null,
  approvalsAgain: false,
  approvalsProblem: "",
  audit: [],
  estop: { engaged: false },
  estopResult: null,
  estopSending: false,
  estopFailure: "",
  resetOpen: false,
  justReset: null,
  warnings: [],
  activeJobsNote: "",
  labStopped: false,
  chat: {
    list: new Map(),
    current: null,
    stream: null,
    nextIndex: 0,
    tools: new Map(),
    bubble: null,
    thinking: null,
    closed: false,
    retry: null,
    attachment: null,
  },
  automations: { available: false, list: null, problem: "", confirmDelete: null, dialog: null },
  timers: {},
};

// -- talking to the server -------------------------------------------------------------------

class ApiError extends Error {
  constructor(status, body) {
    const error = (body && body.error) || {};
    super(error.message ? String(error.message) : "The console answered " + status + ".");
    this.status = status;
    this.type = error.type ? String(error.type) : "http_" + status;
    this.hint = error.hint ? String(error.hint) : "";
    this.details = error.details || {};
  }
}

async function api(method, path, body) {
  const init = { method, cache: "no-store", headers: { Accept: "application/json" } };
  if (method !== "GET") {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body || {});
  }
  let response;
  try {
    response = await fetch(path, init);
  } catch {
    throw new ApiError(0, {
      error: {
        type: "network",
        message: "The console server could not be reached.",
        hint: "The lab keeps running. Check that labmux is still running on this computer.",
      },
    });
  }
  let data = null;
  try {
    data = await response.json();
  } catch {
    data = null;
  }
  if (!response.ok) {
    const error = new ApiError(response.status, data);
    if (response.status === 401 && state.signedIn && path !== "/api/session") signedOut();
    throw error;
  }
  return { status: response.status, data: data || {} };
}

function problemText(error) {
  if (!(error instanceof ApiError)) return String(error);
  return error.hint ? error.message + " " + error.hint : error.message;
}

// -- announcements ---------------------------------------------------------------------------

function announce(text, urgent = false) {
  const region = $(urgent ? "announce-assertive" : "announce-polite");
  if (urgent) {
    region.textContent = "";
    setTimeout(() => (region.textContent = text), 30);
  } else {
    region.append(h("p", { text }));
    while (region.childElementCount > 5) region.firstElementChild.remove();
  }
}

function debounce(name, ms, fn) {
  clearTimeout(state.timers[name]);
  state.timers[name] = setTimeout(fn, ms);
}

function keepFocus(container, rebuild) {
  const active = document.activeElement;
  const key = active && container.contains(active) ? active.dataset.focusKey : null;
  rebuild();
  if (key) {
    const again = [...container.querySelectorAll("[data-focus-key]")].find((el) => el.dataset.focusKey === key);
    if (again) again.focus();
  }
}

// -- start, sign in, sign out ----------------------------------------------------------------

function takeTokenFromAddress() {
  const hash = location.hash || "";
  if (!hash.includes("token=")) return "";
  const token = new URLSearchParams(hash.slice(1)).get("token") || "";
  // The fragment never reaches a server, but it would stay in the address bar
  // and the history; take it out before anything else happens.
  history.replaceState(null, "", location.pathname + location.search);
  return token;
}

let pendingToken = "";

async function boot() {
  pendingToken = takeTokenFromAddress();
  wireFrame();
  try {
    const { data } = await api("GET", "/api/session");
    pendingToken = "";
    startConsole(data);
  } catch (error) {
    if (error.status === 401) showSignIn("");
    else showUnreachable(error);
  }
}

function showUnreachable(error) {
  setConnection("offline");
  const box = $("notices");
  put(
    box,
    h(
      "div",
      { class: "notice level-error", role: "alert" },
      icon("warning"),
      h("p", {}, h("strong", { text: "The console cannot reach labmux. " }), problemText(error)),
      h("button", { class: "btn", type: "button", on: { click: () => location.reload() } }, "Try again"),
    ),
  );
  setTimeout(() => {
    api("GET", "/api/session")
      .then(({ data }) => {
        put(box);
        startConsole(data);
      })
      .catch((again) => (again.status === 401 ? (put(box), showSignIn("")) : showUnreachable(again)));
  }, 3000);
}

function showSignIn(message) {
  state.signedIn = false;
  stopEverything();
  setConnection("signed-out");
  $("main").hidden = true;
  $("who").hidden = true;
  $("approvals-count").hidden = true; // what was waiting when the session ended is not known to be waiting now
  $("signin").hidden = false;
  $("mode-banner").className = "mode-banner mode-unknown";
  $("mode-banner").textContent = "Not signed in";
  $("lab-name").textContent = "operator console";
  document.title = "labmux operator console - sign in";
  const nameInput = $("signin-name");
  nameInput.value = localStorage.getItem(NAME_KEY) || "";
  $("signin-code-note").hidden = !pendingToken;
  $("signin-token-field").hidden = !!pendingToken;
  $("signin-error").textContent = message || "";
  if (pendingToken) (nameInput.value ? $("signin-submit") : nameInput).focus();
  else $("signin-token").focus();
}

async function signIn(event) {
  event.preventDefault();
  const token = pendingToken || $("signin-token").value.trim();
  const operator = $("signin-name").value.trim();
  const error = $("signin-error");
  if (!token) {
    error.textContent = "Enter the sign-in code shown on the terminal where labmux runs.";
    $("signin-token-field").hidden = false;
    $("signin-token").focus();
    return;
  }
  if (!operator) {
    error.textContent = "Enter your name: it is recorded with every decision you make.";
    $("signin-name").focus();
    return;
  }
  $("signin-submit").disabled = true;
  try {
    const { data } = await api("POST", "/api/session", { token, operator });
    localStorage.setItem(NAME_KEY, operator);
    pendingToken = "";
    $("signin-token").value = "";
    error.textContent = "";
    startConsole(data);
  } catch (failure) {
    if (failure.status === 401) {
      pendingToken = "";
      $("signin-code-note").hidden = true;
      $("signin-token-field").hidden = false;
      error.textContent = "That sign-in code is not right. " + failure.hint;
      $("signin-token").focus();
    } else if (failure.status === 429) {
      // Only a wrong code is ever answered like this; the right one is accepted at any time.
      pendingToken = "";
      $("signin-code-note").hidden = true;
      $("signin-token-field").hidden = false;
      error.textContent = "That sign-in code is not right, and there were too many wrong attempts. " + failure.hint;
      $("signin-token").focus();
    } else {
      error.textContent = problemText(failure);
    }
  } finally {
    $("signin-submit").disabled = false;
  }
}

async function signOut() {
  try {
    await api("DELETE", "/api/session", {});
  } catch {
    // Signed out here either way; the server forgets the session within 12 h.
  }
  signedOut("You have signed out.");
}

function signedOut(message = "Your session has ended; sign in again.") {
  if (!state.signedIn && !$("signin").hidden) return;
  showSignIn(message);
}

function stopEverything() {
  if (state.events) state.events.stop();
  state.events = null;
  clearTimeout(state.reconnectTimer);
  closeChatStream();
  closeDevicePanel();
}

function startConsole(session) {
  state.session = session;
  state.signedIn = true;
  $("signin").hidden = true;
  $("main").hidden = false;
  $("who").hidden = false;
  $("operator-name").textContent = session.operator;
  $("lab-name").textContent = session.lab.name;
  renderMode();
  renderChatFrame();
  renderAutomationsFrame();
  updateTitle();
  connectEvents();
}

// -- the frame: header, emergency stop, keyboard ---------------------------------------------

function wireFrame() {
  $("signin-form").addEventListener("submit", signIn);
  $("sign-out").addEventListener("click", signOut);
  $("estop").addEventListener("click", () => engageEstop("EMERGENCY STOP pressed on the operator console"));
  $("approvals-count").addEventListener("click", focusFirstCard);
  document.addEventListener(
    "keydown",
    (event) => {
      const chord = (event.ctrlKey || event.metaKey) && event.shiftKey && !event.altKey;
      if (chord && (event.code === "KeyS" || String(event.key).toLowerCase() === "s")) {
        event.preventDefault();
        event.stopPropagation();
        $("estop").focus();
        engageEstop("EMERGENCY STOP keyboard shortcut on the operator console");
      }
    },
    true,
  );
  setInterval(tick, 1000);
  // Everything that can move an Approve button on the screen: the layout above or inside the
  // cards changing, the page being scrolled, the window being resized.
  if (window.ResizeObserver) {
    const watcher = new ResizeObserver(notePlaces);
    for (const id of ["top", "notices", "approval-cards"]) watcher.observe($(id));
  }
  window.addEventListener("scroll", notePlaces, { capture: true, passive: true });
  window.addEventListener("resize", notePlaces);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state.openDevice) scheduleRead(0);
  });
}

function setConnection(kind) {
  state.connection = kind;
  const el = $("connection");
  const words = {
    connecting: "connecting\u2026",
    live: "live",
    reconnecting: "reconnecting",
    offline: "not connected",
    "signed-out": "signed out",
  };
  el.className = "connection conn-" + kind;
  put(el, icon(kind === "live" ? "dot" : kind === "reconnecting" ? "hourglass" : "dot"), words[kind] || kind);
  const stale = kind === "reconnecting" || kind === "offline";
  const banner = $("stale-banner");
  banner.hidden = !stale || !state.signedIn;
  if (stale) {
    put(
      banner,
      icon("warning"),
      h("strong", { text: "Reconnecting - the lab keeps running; this page is not showing current state." }),
      " The emergency stop button still sends its request.",
    );
  }
  $("main").classList.toggle("stale", stale);
}

function renderMode() {
  const banner = $("mode-banner");
  const devices = state.labDevices;
  const simulated = state.session && state.session.lab.simulated;
  const someSimulated = devices.some((d) => d.simulated);
  if (simulated) {
    banner.className = "mode-banner mode-sim";
    put(banner, icon("sim"), "SIMULATED - no real hardware");
  } else {
    banner.className = "mode-banner mode-real";
    put(banner, icon("warning"), someSimulated ? "REAL HARDWARE (some devices simulated)" : "REAL HARDWARE");
  }
}

function updateTitle() {
  const pending = pendingCards().length;
  const lab = state.session ? state.session.lab.name : "operator console";
  const stopped = state.estop.engaged ? "STOPPED - " : "";
  document.title = stopped + (pending ? "(" + pending + ") " : "") + "labmux - " + lab;
  const count = $("approvals-count");
  count.hidden = !state.signedIn || pending === 0;
  put(count, icon("flag"), pending === 1 ? "1 request waiting for you" : pending + " requests waiting for you");
  $("approvals-empty").hidden = pending > 0 || state.cards.size > 0 || !!state.approvalsProblem;
  $("approvals").classList.toggle("has-pending", pending > 0);
}

function tick() {
  const now = performance.now();
  notePlaces();
  for (const card of state.cards.values()) {
    if (card.resolved) continue;
    const left = (card.deadline - now) / 1000;
    card.timer.textContent = left > 0 ? "expires in " + countdown(left) : "expiring\u2026";
    card.timer.classList.toggle("soon", left < 30);
  }
}

// -- the lab's event stream ------------------------------------------------------------------

function connectEvents() {
  if (state.events) state.events.stop();
  clearTimeout(state.reconnectTimer);
  const heartbeat = (state.session.console && state.session.console.heartbeat_s) || 15;
  const stream = new EventStream(
    "/api/events",
    {
      onOpen: () => {
        state.reconnectDelay = 1000;
      },
      onEvent: (event) => labEvent(event),
      onEnd: ({ status }) => {
        if (state.events !== stream) return;
        if (status === 401) {
          signedOut();
          return;
        }
        setConnection("reconnecting");
        state.reconnectTimer = setTimeout(() => connectEvents(), state.reconnectDelay);
        state.reconnectDelay = Math.min(state.reconnectDelay * 2, 10000);
      },
    },
    (heartbeat * 2.5 + 5) * 1000,
  );
  state.events = stream;
  if (state.connection !== "reconnecting") setConnection("connecting");
  stream.start();
}

function labEvent({ type, data }) {
  const body = (data && data.data) || {};
  switch (type) {
    case "hello":
      setConnection("live");
      applyStatus(body.status || {});
      refreshAll();
      return;
    case "resync":
      applyStatus(body.status || {});
      refreshAll();
      return;
    case "device.state":
      setDeviceState(body.device_id, { state: body.state });
      debounce("status", 400, refreshStatus);
      break;
    case "job.created":
    case "job.updated":
      upsertJob(body);
      debounce("jobs", 600, refreshJobs);
      break;
    case "job.progress":
      patchJob(body);
      break;
    case "approval.requested":
      announce("New request waiting for your decision: " + describeRequest(body) + ".");
      refreshApprovals();
      break;
    case "approval.resolved":
      resolveCard(body);
      break;
    case "estop.engaged":
      if (!state.estopSending) state.estopResult = null; // the audit log brings this engagement's results
      state.estop = body;
      state.estopFailure = "";
      announce("Emergency stop engaged by " + (body.engaged_by || "someone") + ".", true);
      renderEstop();
      debounce("status", 300, refreshStatus);
      break;
    case "estop.reset":
      state.estop = { engaged: false };
      state.estopResult = null;
      // Keep what this page's own reset request reported about the devices it connected.
      const own = state.justReset && Date.now() - state.justReset.at < 15000 ? state.justReset.devices : undefined;
      state.justReset = { operator: body.operator, at: Date.now(), devices: own };
      state.resetOpen = false;
      resetForm = null;
      announce("Emergency stop reset by " + (body.operator || "an operator") + ".", true);
      renderEstop();
      debounce("status", 300, refreshStatus);
      break;
    case "chat.created":
    case "chat.updated":
      chatSummary(body);
      break;
    case "chat.closed":
      chatClosed(body);
      break;
    case "chat.notice":
      chatNotice(body);
      break;
    case "lab.started":
      state.labStopped = false;
      refreshAll();
      break;
    case "lab.stopped":
      // The lab ends every event stream after this; the page keeps saying what closing meant.
      state.labStopped = true;
      announce(LAB_STOPPED_TEXT, true);
      renderNotices();
      break;
    default:
      // A type this page does not know: something changed; look again.
      debounce("status", 500, refreshStatus);
      debounce("jobs", 600, refreshJobs);
  }
  debounce("audit", 700, refreshAudit);
}

function refreshAll() {
  refreshLab();
  refreshJobs();
  refreshAudit();
  refreshApprovals();
  refreshChats();
  refreshAutomations();
}

function quietly(promise) {
  promise.catch((error) => {
    if (error.status === 401) return;
    if (error.status === 0) setConnection("reconnecting");
  });
}

function refreshStatus() {
  quietly(api("GET", "/api/status").then(({ data }) => applyStatus(data)));
}

function refreshLab() {
  quietly(
    api("GET", "/api/lab").then(({ data }) => {
      state.labDevices = Array.isArray(data.devices) ? data.devices : [];
      if (data.emergency_stop) applyEstop(data.emergency_stop);
      renderMode();
      renderDevices();
    }),
  );
}

function refreshJobs() {
  quietly(
    api("GET", "/api/jobs?limit=50").then(({ data }) => {
      const seen = new Set();
      for (const job of data.jobs || []) {
        seen.add(job.job_id);
        storeJob(job);
      }
      for (const [id, job] of state.jobs) if (!seen.has(id) && job.finished) state.jobs.delete(id);
      renderJobs();
    }),
  );
}

function refreshAudit() {
  quietly(
    api("GET", "/api/audit?limit=60").then(({ data }) => {
      state.audit = Array.isArray(data.records) ? data.records : [];
      estopResultFromAudit();
      renderAudit();
    }),
  );
}

function applyStatus(status) {
  if (status.emergency_stop) applyEstop(status.emergency_stop);
  state.warnings = Array.isArray(status.warnings) ? status.warnings.map(String) : [];
  state.activeJobsNote = status.active_jobs_note ? String(status.active_jobs_note) : "";
  if (status.devices && typeof status.devices === "object") {
    for (const [id, info] of Object.entries(status.devices)) setDeviceState(id, info || {});
  }
  for (const job of status.active_jobs || []) upsertJob(job, false);
  renderJobs();
  renderNotices();
  if ((status.pending_approvals || []).some((req) => !state.cards.has(req.approval_id))) refreshApprovals();
}

// -- notices: the lab's warnings and what chats had to say -------------------------------------

const chatNotices = [];

function chatNotice(body) {
  const level = ["info", "warning", "error"].includes(body.level) ? body.level : "warning";
  chatNotices.push({ level, text: String(body.text || ""), chat: body.chat_id, at: Date.now() });
  while (chatNotices.length > 8) chatNotices.shift();
  if (level === "error") announce("Error from a chat: " + body.text, true);
  renderNotices();
}

function renderNotices() {
  const box = $("notices");
  const items = [];
  if (state.labStopped) {
    items.push(h("div", { class: "notice level-error unsafe", role: "alert" }, icon("warning"), h("p", {}, h("strong", { text: "Lab closed: " }), LAB_STOPPED_TEXT)));
  }
  for (const warning of state.warnings) {
    items.push(
      h(
        "div",
        { class: "notice level-warning" },
        icon("warning"),
        h("p", {}, h("strong", { text: "Lab warning: " }), longText(warning)),
      ),
    );
  }
  chatNotices.forEach((notice, index) => {
    const unsafe = notice.text.includes(UNSAFE_MARK);
    items.push(
      h(
        "div",
        { class: "notice level-" + notice.level + (unsafe ? " unsafe" : ""), role: notice.level === "error" ? "alert" : null },
        icon("warning"),
        h(
          "p",
          {},
          h("strong", { text: notice.level === "error" ? "ERROR from a chat: " : "From a chat: " }),
          longText(notice.text),
          h("span", { class: "muted", text: " (" + new Date(notice.at).toLocaleTimeString() + ")" }),
        ),
        h(
          "button",
          {
            class: "btn btn-quiet",
            type: "button",
            "data-focus-key": "notice-" + index,
            on: {
              click: () => {
                chatNotices.splice(index, 1);
                renderNotices();
              },
            },
          },
          "Dismiss",
        ),
      ),
    );
  });
  keepFocus(box, () => put(box, items));
}

// -- emergency stop --------------------------------------------------------------------------

function applyEstop(latch) {
  const was = state.estop.engaged;
  state.estop = latch;
  if (was !== !!latch.engaged || latch.engaged) renderEstop();
}

async function engageEstop(reason) {
  state.estopSending = true;
  state.estopFailure = "";
  renderEstop();
  announce("Emergency stop requested.", true);
  try {
    const { data } = await api("POST", "/api/estop", { reason });
    state.estop = data.emergency_stop || { engaged: true };
    state.estopResult = { source: "console", ...data };
  } catch (error) {
    state.estopFailure =
      error.status === 401
        ? "THE LAB WAS NOT STOPPED: this page is not signed in. Use the hardware emergency stop now, then sign in."
        : "THE LAB MAY NOT HAVE BEEN STOPPED: " + problemText(error) + " Use the hardware emergency stop.";
    announce(state.estopFailure, true);
  } finally {
    state.estopSending = false;
    renderEstop();
    refreshAudit();
  }
}

function estopResultFromAudit() {
  if (!state.estop.engaged) return;
  let engagedSeq = -1;
  let completed = null;
  for (const record of state.audit) {
    // Only this run of the lab: a stop recorded before it started (by an earlier process, or by
    // 'labmux estop engage') stopped devices this process has not even connected.
    if (record.event === "lab.started") {
      engagedSeq = -1;
      completed = null;
    }
    if (record.event === "estop.engaged") engagedSeq = record.seq;
    if (record.event === "estop.completed") completed = record;
  }
  if (completed && completed.seq > engagedSeq && (!state.estopResult || state.estopResult.source !== "console")) {
    state.estopResult = { source: "audit", ...completed };
    renderEstop();
  }
}

function renderEstop() {
  const panel = $("estop-panel");
  const latch = state.estop || {};
  const button = $("estop");
  button.classList.toggle("engaged", !!latch.engaged);
  updateTitle();
  // Re-render only when something shown changed: a reset note being typed must survive the
  // status and audit refreshes that arrive meanwhile.
  const fresh = !!(state.justReset && Date.now() - state.justReset.at < 15000);
  const held = latch.engaged ? heldBack(latch) : [];
  const signature = JSON.stringify([latch, state.estopResult, state.estopSending, state.estopFailure, state.resetOpen, fresh && state.justReset, held]);
  if (signature === renderEstop.last) return;
  renderEstop.last = signature;
  const parts = [];
  if (state.estopSending) {
    parts.push(h("p", { class: "estop-sending", role: "status" }, icon("hourglass"), "Stopping all devices\u2026"));
  }
  if (state.estopFailure) {
    parts.push(h("p", { class: "estop-failure", role: "alert" }, icon("warning"), state.estopFailure));
  }
  if (latch.engaged) {
    parts.push(h("h2", { class: "estop-title" }, icon("stop"), "EMERGENCY STOP ENGAGED"));
    const who = latch.engaged_by ? String(latch.engaged_by) : "unknown";
    parts.push(
      h(
        "p",
        { class: "estop-who" },
        "Engaged by ",
        h("strong", {}, longText(who)),
        latch.engaged_at ? " at " + clock(latch.engaged_at) : "",
        ". Reason: ",
        longText(latch.reason ? String(latch.reason) : "none given"),
        ".",
      ),
    );
    if (latch.warning) parts.push(h("p", { class: "estop-failure" }, icon("warning"), longText(latch.warning)));
    parts.push(renderStopResults(state.estopResult, latch));
    parts.push(
      h(
        "p",
        { class: "estop-explain" },
        "The lab refuses every command that acts until an operator resets the stop. Resetting resumes no cancelled job or protocol.",
      ),
    );
    if (held.length) {
      const effects = latch.held_back && typeof latch.held_back === "object" ? latch.held_back : null;
      parts.push(
        h(
          "p",
          { class: "estop-explain estop-held" },
          "Not connected while the stop is engaged: ",
          longText(held.join(", ")),
          ". Resetting connects them, and connecting initialises an instrument - for some that makes it move",
          effects ? ". What each driver declares its connecting does:" : ".",
        ),
      );
      if (effects) {
        // Before anyone confirms the reset: device by device, what connecting it will do.
        const list = h("ul", { class: "estop-held-effects", "aria-label": "What connecting does, per device" });
        for (const id of held) list.append(h("li", {}, longText(connectEffectsLine(id, effects[id]))));
        parts.push(list);
      }
    }
    parts.push(renderResetControl());
  } else if (fresh) {
    parts.push(
      h(
        "p",
        { class: "estop-was-reset", role: "status" },
        icon("check"),
        "Emergency stop reset by ",
        longText(state.justReset.operator || "an operator"),
        ". Devices stay as they are; nothing restarts by itself.",
      ),
    );
    // The devices the lab had not connected while the stop was engaged, connected by the reset.
    const connected = state.justReset.devices && typeof state.justReset.devices === "object" ? state.justReset.devices : {};
    const ready = Object.keys(connected).filter((id) => !connected[id]).sort();
    if (ready.length) parts.push(h("p", { class: "estop-was-reset" }, "Connected: ", longText(ready.join(", ")), "."));
    for (const [id, failure] of Object.entries(connected)) {
      if (failure) {
        parts.push(
          h(
            "p",
            { class: "estop-failure" },
            icon("warning"),
            longText(id),
            " could not be connected: ",
            longText(errorText(failure)),
            " - fix it, then restart labmux, which connects it (the console has no reconnect of a single device).",
          ),
        );
      }
    }
    setTimeout(renderEstop, 15500);
  }
  keepFocus(panel, () => put(panel, parts));
  panel.hidden = parts.length === 0;
  panel.classList.toggle("engaged", !!latch.engaged);
}

function renderStopResults(result, latch) {
  if (!result && latch && latch.engaged_before_start) {
    // Nothing is coming: this process carried out no stop, and has connected no device.
    return h(
      "p",
      { class: "estop-before-start" },
      "No device was stopped by this process: the emergency stop was already engaged when the lab started, so labmux connected none of its devices and has sent them nothing.",
    );
  }
  if (!result) {
    return h("p", { class: "estop-results-wait" }, "Waiting for the devices' stop results\u2026");
  }
  const devices = result.devices && typeof result.devices === "object" ? result.devices : {};
  const list = h("ul", { class: "stop-results", "aria-label": "Stop result per device" });
  for (const [id, outcome] of Object.entries(devices)) {
    const word = outcome && outcome.outcome ? String(outcome.outcome) : "unknown";
    const ok = word === "stopped";
    const notConnected = word === "not_connected";
    list.append(
      h(
        "li",
        { class: ok ? "ok" : notConnected ? "warn" : "bad" },
        icon(ok ? "check" : "cross"),
        h("strong", {}, longText(id)),
        ": ",
        ok ? "accepted the stop" : notConnected ? "not connected - not stopped by labmux" : "DID NOT CONFIRM STOPPING",
        outcome && outcome.error ? h("span", { class: "detail" }, " - ", longText(errorText(outcome.error))) : null,
      ),
    );
  }
  const extra = [];
  for (const key of ["warning", "message", "jobs_still_running"]) {
    if (result[key]) {
      const text = typeof result[key] === "string" ? result[key] : prettyJson(result[key]);
      const bad = key !== "message" || text.includes(UNSAFE_MARK);
      extra.push(h("p", { class: bad ? "estop-failure" : "estop-message" }, longText(text)));
    }
  }
  if (Array.isArray(result.problems)) {
    for (const problem of result.problems) extra.push(h("p", { class: "estop-failure" }, longText(valueText(problem))));
  }
  return h("div", { class: "estop-results" }, list.childElementCount ? list : null, extra);
}

let resetForm = null;

function renderResetControl() {
  const toggle = h(
    "button",
    {
      class: "btn btn-reset",
      type: "button",
      "aria-expanded": state.resetOpen ? "true" : "false",
      "aria-controls": "reset-form",
      "data-focus-key": "reset-toggle",
      on: {
        click: () => {
          state.resetOpen = !state.resetOpen;
          if (!state.resetOpen) resetForm = null; // cancelled: what was typed is discarded
          renderEstop();
          if (state.resetOpen) $("reset-note").focus();
        },
      },
    },
    state.resetOpen ? "Cancel reset" : "Reset\u2026",
  );
  if (!state.resetOpen) return h("div", { class: "reset-box" }, toggle);
  if (!resetForm) resetForm = buildResetForm();
  return h("div", { class: "reset-box" }, toggle, resetForm);
}

// The form is built once per reset and kept across re-renders of the panel, so that
// what the operator typed and ticked is never lost to a refresh.
function buildResetForm() {
  const note = h("textarea", {
    id: "reset-note",
    rows: "2",
    maxlength: "500",
    required: true,
    "aria-describedby": "reset-note-help",
    "data-focus-key": "reset-note",
  });
  const ack = h("input", { id: "reset-ack", type: "checkbox", "data-focus-key": "reset-ack" });
  const error = h("p", { class: "form-error", role: "alert" });
  const form = h(
    "form",
    { id: "reset-form", class: "reset-form", novalidate: true },
    h("div", { class: "field" }, h("label", { for: "reset-note", text: "What was wrong, and why is it safe to continue?" }), note),
    h("p", { id: "reset-note-help", class: "help", text: "Required. It is recorded in the audit log with your name." }),
    h("div", { class: "check-row" }, ack, h("label", { for: "reset-ack", text: "I have checked the instruments and it is safe to let the lab act again." })),
    error,
    h("button", { class: "btn btn-primary", type: "submit", "data-focus-key": "reset-submit" }, "Reset the emergency stop"),
  );
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    error.textContent = "";
    const text = note.value.trim();
    if (!text) {
      error.textContent = "Write what was wrong and why it is safe to continue.";
      note.focus();
      return;
    }
    if (!ack.checked) {
      error.textContent = "Tick the acknowledgement to reset.";
      ack.focus();
      return;
    }
    try {
      const { data } = await api("POST", "/api/estop/reset", { note: text, acknowledged: true });
      if (data.emergency_stop) state.estop = data.emergency_stop;
      if (!state.estop.engaged) {
        state.estopResult = null;
        state.resetOpen = false;
        resetForm = null;
        state.justReset = { operator: state.session.operator, at: Date.now(), devices: data.devices };
        renderEstop();
        $("estop").focus();
      }
    } catch (failure) {
      error.textContent = "Not reset: " + problemText(failure);
    }
  });
  return form;
}

// -- approvals -------------------------------------------------------------------------------

function pendingCards() {
  return [...state.cards.values()].filter((card) => !card.resolved);
}

function describeRequest(req) {
  const items = Array.isArray(req.items) ? req.items : [];
  if (req.kind === "protocol") return visible("a protocol of " + (req.plan || items).length + " steps from " + req.actor);
  const item = items[0] || {};
  return visible((item.device_id || "?") + " " + (item.command || "") + " from " + (req.actor || "?"));
}

/** Text on an approval card: wraps anywhere, and no character in it acts on the display. */
function shown(value) {
  return longText(visible(value));
}

function refreshApprovals() {
  if (state.approvalsLoading) {
    state.approvalsAgain = true;
    return state.approvalsLoading;
  }
  state.approvalsLoading = api("GET", "/api/approvals")
    .then(({ data }) => {
      const seen = new Set();
      for (const req of data.approvals || []) {
        if (!req || typeof req !== "object") continue;
        seen.add(req.approval_id);
        try {
          upsertCard(req);
        } catch (error) {
          // A request this page fails to draw is still waiting: say so, keep the count right,
          // and go on to the others.  It cannot be approved from here.
          upsertCard(req, error);
        }
      }
      for (const card of state.cards.values()) {
        if (!card.resolved && !card.busy && !seen.has(card.id)) {
          resolveCard({ approval_id: card.id, outcome: "gone" });
        }
      }
      approvalsProblem("");
      updateTitle();
      refreshToolWaits();
    })
    .catch((error) => {
      if (error && error.status === 401) return;
      // Not knowing what is waiting is not the same as nothing waiting: say so, and ask again.
      approvalsProblem(problemText(error));
      debounce("approvals-retry", 3000, refreshApprovals);
    })
    .finally(() => {
      state.approvalsLoading = null;
      if (state.approvalsAgain) {
        state.approvalsAgain = false;
        refreshApprovals();
      }
    });
  return state.approvalsLoading;
}

function approvalsProblem(text) {
  state.approvalsProblem = text;
  $("approvals-problem").textContent = text
    ? "The waiting requests could not be loaded, so requests may be waiting that this page does not show. " + text
    : "";
  updateTitle();
}

function upsertCard(req, failure) {
  const existing = state.cards.get(req.approval_id);
  const now = performance.now();
  if (existing) {
    if (typeof req.seconds_left === "number") existing.deadline = now + req.seconds_left * 1000;
    return;
  }
  const card = failure ? buildBrokenCard(req, now) : buildCard(req, now);
  state.cards.set(card.id, card);
  $("approval-cards").append(card.el);
  updateApprove(card);
  tick();
  updateTitle();
  // Deny is the default: if nothing else has the focus, it goes there.
  if (!document.activeElement || document.activeElement === document.body) card.deny.focus();
}

// What stands in for a request that buildCard could not draw: it says that something is
// waiting, counts as pending, and offers only Deny.
function buildBrokenCard(req, now) {
  const id = String(req.approval_id);
  const card = {
    id,
    req: { approval_id: id, kind: "", actor: "an unreadable request", items: [] },
    broken: true,
    resolved: false,
    busy: false,
    checks: [],
    deadline: now + (typeof req.seconds_left === "number" ? req.seconds_left : 300) * 1000,
    readyAt: now,
  };
  card.comment = h("textarea", { hidden: true, "aria-hidden": "true", tabindex: "-1" });
  card.timer = h("span", { class: "timer", role: "timer" });
  card.error = h("p", { class: "card-error", role: "alert" });
  card.why = h("p", { class: "approve-why" });
  card.deny = h("button", { class: "btn btn-deny", type: "button", on: { click: () => decide(card, false) } }, icon("cross"), "Deny");
  card.approve = h("button", { class: "btn btn-approve", type: "button", hidden: true, "aria-disabled": "true" }, "Approve");
  card.outcome = h("p", { class: "card-outcome", role: "status", hidden: true });
  card.el = h(
    "article",
    { class: "card risk-high broken", "data-approval-id": id },
    h("h3", {}, icon("warning"), "A request is waiting that this page cannot display"),
    h(
      "p",
      { class: "card-error" },
      "Request ",
      h("code", {}, shown(id)),
      " is waiting for a decision, but this page failed to draw it, so it cannot be approved here. Deny it, or let it expire: nothing of it runs without an approval.",
    ),
    h("p", { class: "card-meta" }, card.timer),
    card.error,
    h("div", { class: "card-actions" }, card.deny),
    card.why,
    card.outcome,
  );
  return card;
}

function buildCard(req, now) {
  const id = String(req.approval_id);
  const items = Array.isArray(req.items) ? req.items : [];
  const risk = String(req.max_risk || "unknown").replace(/[^a-z_]/g, "");
  const simulatedAll = items.length > 0 && items.every((item) => item.simulated === true);
  const headingId = "card-" + id.replace(/[^A-Za-z0-9_-]/g, "_");
  const card = {
    id,
    req,
    resolved: false,
    busy: false,
    checks: [],
    deadline: now + (typeof req.seconds_left === "number" ? req.seconds_left : 300) * 1000,
    movedAt: now,
    readyAt: risk === "high" ? Math.max(now + 1500, now + (Number(req.approve_in_s) || 0) * 1000) : now + (Number(req.approve_in_s) || 0) * 1000,
  };

  const devices = [...new Map(items.map((item) => [item.device_id, item])).values()];
  const heading =
    req.kind === "protocol"
      ? "Protocol of " + (Array.isArray(req.plan) && req.plan.length ? req.plan.length : items.length) + " steps"
      : items.length
        ? visible(String(items[0].device_name || items[0].device_id) + ": " + String(items[0].command))
        : visible(String(req.title || id));

  const facts = h("dl", { class: "facts" });
  const fact = (term, ...value) => facts.append(h("dt", { text: term }), h("dd", {}, ...value));
  fact("Asked by", h("span", { class: "who-asks" }, icon("person"), shown(req.actor || "unknown")), " via ", shown(req.source || "unknown"));
  for (const item of devices) {
    const vendor = h("span", { class: "vendor muted" });
    deviceInfo(item.device_id).then((info) => {
      const text = [info.vendor, info.model].filter(Boolean).join(" ");
      if (text) vendor.textContent = " - " + visible(text);
    });
    fact(
      "Device",
      h("strong", {}, shown(item.device_name || item.device_id)),
      " (",
      h("code", {}, shown(item.device_id)),
      ")",
      vendor,
      item.simulated ? h("span", { class: "tag tag-sim" }, "simulated") : h("span", { class: "tag tag-real" }, "real hardware"),
      item.maturity && item.maturity !== "verified"
        ? h("span", { class: "maturity" }, icon("warning"), "driver maturity: " + visible(item.maturity) + " (not verified)")
        : null,
    );
  }
  if (req.operator_only) fact("Decision", "Only a person at the console may decide this.");

  const body = [];
  if (req.kind === "protocol") {
    body.push(
      h(
        "div",
        { class: "requester-words" },
        h("p", { class: "requester-label", text: "The requester's own words (protocol name):" }),
        h("blockquote", {}, shown(req.title || "")),
      ),
    );
    // Time is part of what is approved: how long the plan's waits take.
    const least = Number(req.min_duration_s) || 0;
    const most = Number(req.max_duration_s) || 0;
    if (most > 0) {
      body.push(
        h(
          "p",
          { class: "plan-time" },
          icon("hourglass"),
          "The waits in this plan add up to at least " + duration(least) + (most > least ? "; with the time limits of its conditions it can take up to " + duration(most) : "") + ". The commands take their own time on top.",
        ),
      );
    }
  }

  const itemBox = h("div", { class: "items" });
  for (const item of items) itemBox.append(renderItem(item, req.kind === "protocol"));
  body.push(itemBox);

  if (req.kind === "protocol" && Array.isArray(req.plan) && req.plan.length) {
    // Which steps need the approval is what the request's items say (those with reasons).
    // The line itself is shown whole and as it is: parts of it are the requester's (a text
    // parameter, a note on the step), so nothing is read out of it and no part of it is
    // shown as if labmux had said it.
    const flagged = new Set(
      items.filter((item) => item.step && Array.isArray(item.reasons) && item.reasons.length).map((item) => item.step),
    );
    const plan = h("ol", { class: "plan" });
    req.plan.forEach((line, index) => {
      const isFlagged = flagged.has(index + 1);
      plan.append(
        h(
          "li",
          { class: isFlagged ? "flagged" : "" },
          h("code", {}, shown(line)),
          isFlagged ? h("span", { class: "flag" }, icon("flag"), "needs approval") : null,
        ),
      );
    });
    body.push(h("h4", { text: "The whole plan, in order" }), plan);
  }

  const reasons = [...new Set([...(req.reasons || [])].map(String))];
  if (reasons.length) body.push(h("ul", { class: "reasons" }, reasons.map((reason) => h("li", {}, shown(reason)))));

  const required = Array.isArray(req.required_checks) ? req.required_checks.map(String) : [];
  const checks = h("fieldset", { class: "checks" });
  if (required.length) {
    checks.append(h("legend", { text: "Confirm each of these before approving" }));
    required.forEach((text, index) => {
      const boxId = headingId + "-check-" + index;
      const input = h("input", { type: "checkbox", id: boxId, on: { change: () => updateApprove(card) } });
      card.checks.push({ text, input });
      checks.append(h("div", { class: "check-row" }, input, h("label", { for: boxId }, shown(text))));
    });
  } else {
    checks.append(h("legend", { text: "Operator checks" }), h("p", { class: "muted", text: "This request names no checks." }));
  }

  const commentId = headingId + "-comment";
  card.comment = h("textarea", { id: commentId, rows: "1", maxlength: "500" });
  const comment = h("div", { class: "field comment" }, h("label", { for: commentId, text: "Comment (optional, recorded with your decision)" }), card.comment);

  card.timer = h("span", { class: "timer", role: "timer" });
  const meta = h(
    "p",
    { class: "card-meta" },
    "Request ",
    h("code", {}, shown(id)),
    " \u00b7 digest ",
    h("code", {}, shown(req.digest || "")),
    " \u00b7 job ",
    h("code", {}, shown(req.job_id || "")),
    " \u00b7 ",
    card.timer,
  );

  card.error = h("p", { class: "card-error", role: "alert" });
  card.why = h("p", { class: "approve-why", id: headingId + "-why" });
  card.deny = h("button", { class: "btn btn-deny", type: "button", on: { click: () => decide(card, false) } }, icon("cross"), "Deny");
  card.approve = h(
    "button",
    { class: "btn btn-approve", type: "button", "aria-describedby": headingId + "-why", on: { click: () => decide(card, true) } },
    icon("check"),
    "Approve",
  );
  card.outcome = h("p", { class: "card-outcome", role: "status", hidden: true });

  card.el = h(
    "article",
    { class: "card risk-" + risk, "aria-labelledby": headingId, "data-approval-id": id },
    h(
      "div",
      { class: "card-top" },
      h("span", { class: "mode-tag " + (simulatedAll ? "mode-sim" : "mode-real") }, icon(simulatedAll ? "sim" : "warning"), simulatedAll ? "SIMULATED" : "REAL HARDWARE"),
      h("span", { class: "risk-badge risk-" + risk }, icon(risk === "high" ? "warning" : "flag"), riskWords(risk)),
    ),
    h("h3", { id: headingId }, longText(heading)),
    facts,
    body,
    checks,
    comment,
    meta,
    card.error,
    h("div", { class: "card-actions" }, card.deny, card.approve),
    card.why,
    card.outcome,
  );
  return card;
}

function renderItem(item, inProtocol) {
  const params = item.params && typeof item.params === "object" ? Object.entries(item.params) : [];
  const units = item.units || {};
  const ranges = item.ranges || {};
  const table = params.length
    ? h(
        "table",
        { class: "params" },
        h("caption", { class: "sr-only", text: "Parameters of " + visible(item.command) }),
        h("thead", {}, h("tr", {}, ["Parameter", "Value", "Unit", "Allowed"].map((t) => h("th", { scope: "col", text: t })))),
        h(
          "tbody",
          {},
          params.map(([name, value]) =>
            h(
              "tr",
              {},
              h("th", { scope: "row" }, shown(name)),
              h("td", { class: "value" }, longText(exactText(value))),
              h("td", {}, shown(own(units, name) ? unitText(units[name]) : "")),
              h("td", { class: "muted" }, shown(own(ranges, name) && ranges[name] ? String(ranges[name]) : "")),
            ),
          ),
        ),
      )
    : h("p", { class: "muted", text: "No parameters." });
  const reasons = [...new Set((Array.isArray(item.reasons) ? item.reasons : []).map(String))];
  const risk = String(item.risk || "unknown").replace(/[^a-z_]/g, "");
  // What the instrument itself reports about this command: the driver's text, shown as such.
  const said = Array.isArray(item.instrument_notes) ? item.instrument_notes.map(String) : [];
  const earliest = Number(item.earliest_start_s) || 0;
  const latest = Number(item.latest_start_s) || 0;
  const when = [];
  if (earliest > 0) when.push("starts no earlier than " + duration(earliest) + " after your approval");
  if (latest > earliest) when.push("the waits before it can take up to " + duration(latest));
  return h(
    "div",
    { class: "item risk-" + risk },
    h(
      "p",
      { class: "item-head" },
      inProtocol && item.step ? h("span", { class: "step", text: "Step " + visible(item.step) }) : null,
      h("span", { class: "command" }, "Command ", h("strong", {}, shown(item.command))),
      " on ",
      h("code", {}, shown(item.device_id)),
      h("span", { class: "risk-badge small risk-" + risk }, visible(riskWords(item.risk))),
    ),
    h("p", { class: "call" }, h("code", {}, shown(item.call || ""))),
    table,
    item.summary ? h("p", { class: "summary muted" }, shown(item.summary)) : null,
    when.length ? h("p", { class: "item-when" }, icon("hourglass"), "When: " + when.join("; ") + ".") : null,
    said.length
      ? h(
          "div",
          { class: "instrument-says" },
          h("p", { class: "requester-label", text: "The instrument says (the driver's words, not labmux's):" }),
          h("ul", {}, said.map((line) => h("li", {}, shown(line)))),
        )
      : null,
    reasons.length ? h("ul", { class: "reasons" }, reasons.map((reason) => h("li", {}, shown(reason)))) : null,
  );
}

function own(object, key) {
  return Object.prototype.hasOwnProperty.call(object, key);
}

// Where a card's Approve button is on the screen, noted whenever that may have changed.
function notePlace(card) {
  if (card.resolved || card.broken) return;
  const rect = card.approve.getBoundingClientRect();
  const place = Math.round(rect.left) + "," + Math.round(rect.top);
  if (place === card.place) return;
  card.place = place;
  card.movedAt = performance.now();
  updateApprove(card);
}

function notePlaces() {
  for (const card of state.cards.values()) notePlace(card);
}

function updateApprove(card) {
  if (card.resolved) return;
  if (card.broken) {
    card.blocked = "This page cannot display the request, so it cannot be approved here.";
    card.deny.setAttribute("aria-disabled", card.busy ? "true" : "false");
    card.why.textContent = card.busy ? "Sending your decision\u2026" : card.blocked;
    return;
  }
  const missing = card.checks.filter((check) => !check.input.checked).length;
  const wait = card.readyAt - performance.now();
  const settle = card.movedAt + APPROVE_SETTLE_MS - performance.now();
  let why = "";
  if (card.busy) why = "Sending your decision\u2026";
  else if (missing) why = "Approve is available once every check is ticked (" + missing + " left).";
  else if (wait > 0) {
    why = "High risk: Approve becomes available a moment after the request appears. Read it first.";
    clearTimeout(card.waitTimer);
    card.waitTimer = setTimeout(() => updateApprove(card), wait + 30);
  } else if (settle > 0) {
    why = "This request has just appeared or moved on the page: Approve is available in a moment. Check that it is the one you mean.";
    clearTimeout(card.waitTimer);
    card.waitTimer = setTimeout(() => updateApprove(card), settle + 30);
  }
  card.blocked = why;
  card.approve.setAttribute("aria-disabled", why ? "true" : "false");
  card.deny.setAttribute("aria-disabled", card.busy ? "true" : "false");
  card.why.textContent = why || "Approve lets the lab run exactly what is shown above.";
}

async function decide(card, approved) {
  if (card.resolved || card.busy) return;
  if (approved) {
    notePlace(card); // has the button moved since anything last looked?
    updateApprove(card);
  }
  if (approved && card.blocked) {
    card.error.textContent = card.blocked;
    return;
  }
  const body = { approved };
  const comment = card.comment.value.trim();
  if (comment) body.comment = comment;
  if (approved) {
    body.confirmed_checks = card.checks.filter((check) => check.input.checked).map((check) => check.text);
    if (card.req.digest) body.digest = String(card.req.digest);
  }
  card.busy = true;
  card.error.textContent = "";
  updateApprove(card);
  try {
    const { status, data } = await api("POST", "/api/approvals/" + encodeURIComponent(card.id), body);
    if (status === 202) {
      card.busy = false;
      card.error.textContent = String(data.message || "Your decision was sent; the lab has not confirmed it yet. Watch the job.");
      updateApprove(card);
    } else {
      resolveCard({ approval_id: card.id, outcome: data.outcome, approver: data.approver, channel: data.channel });
    }
  } catch (error) {
    card.busy = false;
    if (error.type === "unknown_approval") {
      resolveCard({ approval_id: card.id, outcome: "gone" });
      return;
    }
    if (error.type === "approval_already_decided") {
      const first = (error.details && error.details.first) || {};
      resolveCard({ approval_id: card.id, outcome: "already_decided", first, message: error.message });
      return;
    }
    if (error.type === "superseded") {
      resolveCard({ approval_id: card.id, outcome: (error.details && error.details.outcome) || "gone" });
      return;
    }
    card.error.textContent = (approved ? "Not approved: " : "Not denied: ") + problemText(error);
    updateApprove(card);
  }
}

function resolveCard(body) {
  const card = state.cards.get(body.approval_id);
  if (!card) return;
  if (card.resolved) return;
  card.resolved = true;
  clearTimeout(card.waitTimer);
  const by = body.approver ? visible(" by " + body.approver + (body.channel ? " via " + body.channel : "")) : "";
  const words = {
    approved: "Approved" + by + ". The lab runs it now.",
    denied: "Denied" + by + ". Nothing was run.",
    expired: "Expired: nobody decided in time. Nothing was run.",
    cancelled: "Withdrawn: the request was cancelled (by its requester, a stop or the emergency stop). Nothing was run.",
    unavailable: "Ended: no operator channel was available. Nothing was run.",
    altered: "Ended: the request changed after it was shown. Nothing was run.",
    gone: "No longer waiting: it was answered elsewhere, withdrawn or expired.",
  };
  const outcome = String(body.outcome || "gone");
  let text = own(words, outcome) ? words[outcome] : "Ended: " + visible(outcome) + by + ".";
  if (outcome === "already_decided") {
    // The lab's words: "approval apr-1 was already approved by ana (console)".
    const first = body.first || {};
    const verdict = first.approved === true ? "approved" : first.approved === false ? "declined" : "decided";
    const who = first.approver ? " by " + visible(first.approver) + (first.channel ? " (" + visible(first.channel) + ")" : "") : "";
    text = "Already " + verdict + who + ": your answer was not taken.";
  }
  card.el.classList.add("resolved", "outcome-" + outcome.replace(/[^a-z_]/g, "-"));
  card.outcome.hidden = false;
  put(card.outcome, icon(outcome === "approved" ? "check" : "cross"), text);
  card.timer.textContent = "";
  card.why.textContent = "";
  for (const el of card.el.querySelectorAll("button, input, textarea")) {
    el.setAttribute("aria-disabled", "true");
    if (el.tagName !== "BUTTON") el.disabled = true;
  }
  announce("Request " + describeRequest(card.req) + ": " + text);
  updateTitle();
  refreshToolWaits();
  setTimeout(() => removeCard(card), RESOLVED_CARD_MS);
}

function removeCard(card) {
  const hadFocus = card.el.contains(document.activeElement);
  card.el.remove();
  state.cards.delete(card.id);
  updateTitle();
  if (hadFocus) {
    const next = pendingCards()[0];
    if (next) next.deny.focus();
    else $("approvals").focus();
  }
}

function focusFirstCard() {
  const first = pendingCards()[0];
  if (!first) return;
  first.el.scrollIntoView({ block: "start", behavior: prefersReducedMotion() ? "auto" : "smooth" });
  first.deny.focus({ preventScroll: true });
}

function prefersReducedMotion() {
  return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

function deviceInfo(id) {
  if (!state.deviceInfo.has(id)) {
    state.deviceInfo.set(
      id,
      api("GET", "/api/devices/" + encodeURIComponent(id))
        .then(({ data }) => data)
        .catch(() => {
          state.deviceInfo.delete(id);
          return {};
        }),
    );
  }
  return state.deviceInfo.get(id);
}

// -- devices ---------------------------------------------------------------------------------

const STATE_WORDS = { idle: "ready", busy: "busy", error: "error", disconnected: "disconnected", stopped: "stopped" };

function setDeviceState(id, info) {
  if (!id) return;
  const current = state.deviceStates[id] || {};
  state.deviceStates[id] = info.busy_with !== undefined || info.error !== undefined ? info : { ...current, ...info };
  if (info.state !== "busy") delete state.deviceStates[id].busy_with;
  if (info.state !== "error") delete state.deviceStates[id].error;
  // Only a device that is not connected can have been held back by the emergency stop.
  if (info.state !== "disconnected") delete state.deviceStates[id].connection;
  const row = state.deviceRows.get(id);
  if (row) renderDeviceState(row, id);
}

function renderDevices() {
  const list = $("device-list");
  if (!state.labDevices.length) {
    put(list, h("p", { class: "empty", text: "This lab has no devices." }));
    return;
  }
  const order = state.labDevices.map((d) => String(d.id));
  const known = new Set(order);
  for (const [id, row] of state.deviceRows) {
    if (!known.has(id)) {
      row.el.remove();
      state.deviceRows.delete(id);
    }
  }
  if (!list.querySelector(".device")) put(list);
  for (const device of state.labDevices) {
    const id = String(device.id);
    let row = state.deviceRows.get(id);
    if (!row) {
      row = buildDeviceRow(device);
      state.deviceRows.set(id, row);
    }
    row.device = device;
    renderDeviceHead(row);
    if (!state.deviceStates[id] && device.state) {
      state.deviceStates[id] = { state: device.state, busy_with: device.busy_with, error: device.error, connection: device.connection };
    }
    renderDeviceState(row, id);
    if (row.el.parentNode !== list || list.children[order.indexOf(id)] !== row.el) list.append(row.el);
  }
}

function buildDeviceRow(device) {
  const id = String(device.id);
  const key = id.replace(/[^A-Za-z0-9_-]/g, "_");
  const row = { id };
  row.name = h("h3", { class: "device-name" });
  row.state = h("span", { class: "state" });
  row.tag = h("span", { class: "tag" });
  row.caps = h("p", { class: "caps muted" });
  row.result = h("div", { class: "device-result", role: "status" });
  row.detail = h("div", { class: "device-detail", id: "device-detail-" + key, hidden: true });
  row.toggle = h(
    "button",
    { class: "btn btn-quiet", type: "button", "aria-expanded": "false", "aria-controls": "device-detail-" + key, on: { click: () => toggleDevice(id) } },
    "Details",
  );
  row.stop = h("button", { class: "btn btn-stop", type: "button", on: { click: () => stopDevice(id) } }, icon("stop"), "Stop");
  row.el = h(
    "article",
    { class: "device", "data-device-id": id },
    h("div", { class: "device-head" }, row.name, row.state),
    h("div", { class: "device-sub" }, row.tag, row.caps),
    h("div", { class: "device-actions" }, row.toggle, row.stop),
    row.result,
    row.detail,
  );
  return row;
}

function renderDeviceHead(row) {
  const device = row.device;
  const name = String(device.name || device.id);
  put(row.name, longText(name), name !== String(device.id) ? h("span", { class: "device-id" }, " ", h("code", {}, longText(device.id))) : null);
  row.tag.className = "tag " + (device.simulated ? "tag-sim" : "tag-real");
  row.tag.textContent = device.simulated ? "simulated" : "real hardware";
  row.caps.textContent = Array.isArray(device.capabilities) && device.capabilities.length ? device.capabilities.join(", ") : "";
  row.stop.setAttribute("aria-label", "Stop " + name);
  row.toggle.setAttribute("aria-label", "Details of " + name);
}

function renderDeviceState(row, id) {
  const info = state.deviceStates[id] || {};
  const word = String(info.state || "unknown");
  const label = STATE_WORDS[word] || word;
  row.state.className = "state state-" + word.replace(/[^a-z_]/g, "");
  const iconName = { idle: "check", busy: "hourglass", error: "warning", disconnected: "cross" }[word] || "dot";
  put(
    row.state,
    icon(iconName),
    label,
    info.busy_with ? h("span", { class: "detail" }, " (", longText(valueText(info.busy_with)), ")") : null,
    info.error ? h("span", { class: "detail" }, ": ", longText(errorText(info.error))) : null,
    // "not connected: the emergency stop is engaged": nothing was initialised; a reset connects it.
    info.connection ? h("span", { class: "detail" }, ": ", longText(valueText(info.connection)), " - resetting the emergency stop connects it") : null,
  );
}

// The devices the lab has not connected because of the stop: what the lab says it holds back
// (status, emergency_stop.held_back), else the devices marked so in their state.
function heldBack(latch) {
  if (latch && latch.held_back && typeof latch.held_back === "object") return Object.keys(latch.held_back).sort();
  return Object.entries(state.deviceStates)
    .filter(([, info]) => info && info.connection)
    .map(([id]) => id)
    .sort();
}

// The same words as labmux.lab.connect_effects_line, so that the three reset confirmations agree.
function connectEffectsLine(id, effects) {
  const said = typeof effects === "string" && effects ? effects : "its driver declares no effect of connecting (it may still initialise the instrument)";
  return id + " - " + said;
}

async function stopDevice(id) {
  const row = state.deviceRows.get(id);
  if (!row) return;
  put(row.result, h("p", { class: "stopping" }, icon("hourglass"), "Stopping\u2026"));
  try {
    const { data } = await api("POST", "/api/devices/" + encodeURIComponent(id) + "/stop", { reason: "Stop pressed on the operator console" });
    const outcome = String(data.outcome || "unknown");
    const parts = [];
    if (outcome === "stopped") {
      parts.push(
        h(
          "p",
          { class: "ok" },
          icon("check"),
          "Accepted the stop at " + clock(Date.now() / 1000) + ". Parts that were moving may still be coming to rest: read the device's state before anyone reaches in.",
        ),
      );
    }
    else if (outcome === "not_connected") parts.push(h("p", { class: "warn" }, icon("warning"), "Not connected: labmux could not send a stop."));
    else parts.push(h("p", { class: "bad" }, icon("cross"), "DID NOT CONFIRM STOPPING: ", longText(errorText(data.error) || outcome)));
    for (const text of unsafeTexts([data.warning, data.problems, data.jobs_still_running])) parts.push(h("p", { class: "bad" }, icon("warning"), longText(text)));
    if (data.warning && !String(data.warning).includes(UNSAFE_MARK)) parts.push(h("p", { class: "warn" }, longText(valueText(data.warning))));
    if (Array.isArray(data.cancelled_jobs) && data.cancelled_jobs.length) {
      parts.push(h("p", { class: "muted" }, "Cancelled jobs: ", longText(data.cancelled_jobs.map(valueText).join(", "))));
    }
    put(row.result, parts);
  } catch (error) {
    put(row.result, h("p", { class: "bad", role: "alert" }, icon("cross"), "NOT STOPPED: ", problemText(error), " Use the hardware stop if needed."));
  }
}

function toggleDevice(id) {
  if (state.openDevice === id) closeDevicePanel();
  else openDevicePanel(id);
}

function closeDevicePanel() {
  clearTimeout(state.readTimer);
  const row = state.openDevice ? state.deviceRows.get(state.openDevice) : null;
  if (row) {
    row.detail.hidden = true;
    row.toggle.setAttribute("aria-expanded", "false");
    row.el.classList.remove("open");
  }
  state.openDevice = null;
}

async function openDevicePanel(id) {
  closeDevicePanel();
  const row = state.deviceRows.get(id);
  if (!row) return;
  state.openDevice = id;
  row.el.classList.add("open");
  row.detail.hidden = false;
  row.toggle.setAttribute("aria-expanded", "true");
  put(row.detail, h("p", { class: "muted", text: "Loading\u2026" }));
  let info;
  try {
    info = (await api("GET", "/api/devices/" + encodeURIComponent(id))).data;
    state.deviceInfo.set(id, Promise.resolve(info));
  } catch (error) {
    put(row.detail, h("p", { class: "bad" }, problemText(error)));
    return;
  }
  if (state.openDevice !== id) return;
  row.values = h("tbody");
  row.readNote = h("p", { class: "muted read-note" });
  const props = info.properties && typeof info.properties === "object" ? Object.keys(info.properties) : [];
  for (const name of props) {
    row.values.append(h("tr", { "data-property": name }, h("th", { scope: "row" }, longText(name)), h("td", { class: "value" }, "\u2026"), h("td", {})));
  }
  const identity = info.identity && typeof info.identity === "object" ? Object.entries(info.identity) : [];
  const facts = h("dl", { class: "facts" });
  const fact = (term, value) => (value ? facts.append(h("dt", { text: term }), h("dd", {}, longText(valueText(value)))) : null);
  fact("Vendor / model", [info.vendor, info.model].filter(Boolean).join(" "));
  fact("Driver", info.driver);
  fact("Maturity", info.maturity ? info.maturity + (info.maturity === "verified" ? "" : " (not verified)") : "");
  fact("Simulated", info.simulated ? "yes" : "no - real hardware");
  for (const [key, value] of identity) fact("Identity: " + key, value);
  fact("Description", info.description);
  fact("Notes", info.notes);

  const commands = info.commands && typeof info.commands === "object" ? Object.entries(info.commands) : [];
  const commandItems = commands.map(([name, spec]) => {
    const params = spec && spec.params && spec.params.properties ? Object.entries(spec.params.properties) : [];
    const paramText = params
      .map(([p, schema]) => {
        const unit = schema && schema["x-unit"] ? unitText(schema["x-unit"]) : "";
        return unit ? p + " [" + unit + "]" : p;
      })
      .join(", ");
    const risk = String((spec && spec.risk) || "unknown");
    return h(
      "li",
      {},
      h("p", { class: "command-line" }, h("code", { class: "command-name" }, longText(name)), h("span", { class: "risk-badge small risk-" + risk }, riskWords(risk))),
      h("p", { class: "command-params muted" }, paramText ? ["Parameters: ", longText(paramText)] : "No parameters."),
      spec && spec.description ? h("p", { class: "command-desc muted" }, longText(spec.description)) : null,
    );
  });
  put(
    row.detail,
    h("h4", { text: "Properties (refreshed every 2 s while open)" }),
    props.length
      ? h("table", { class: "props" }, h("thead", {}, h("tr", {}, ["Property", "Value", "Unit"].map((t) => h("th", { scope: "col", text: t })))), row.values)
      : h("p", { class: "muted", text: "This device has no properties." }),
    row.readNote,
    h("h4", { text: "Commands it offers (for reference; this page does not send commands)" }),
    commandItems.length ? h("ul", { class: "commands" }, commandItems) : h("p", { class: "muted", text: "No commands." }),
    h("h4", { text: "About this device" }),
    facts,
  );
  scheduleRead(0);
}

function scheduleRead(delay) {
  clearTimeout(state.readTimer);
  const id = state.openDevice;
  if (!id) return;
  state.readTimer = setTimeout(async () => {
    if (state.openDevice !== id) return;
    if (document.hidden) return; // resumes on visibilitychange
    const row = state.deviceRows.get(id);
    try {
      const { data } = await api("POST", "/api/devices/" + encodeURIComponent(id) + "/read", {});
      if (state.openDevice !== id || !row || !row.values) return;
      const values = data.properties || {};
      for (const tr of row.values.children) {
        const reading = values[tr.dataset.property];
        if (!reading) continue;
        const [, valueCell, unitCell] = tr.children;
        if (reading.error) {
          valueCell.className = "value bad";
          put(valueCell, icon("warning"), longText("could not read: " + errorText(reading.error)));
          unitCell.textContent = "";
        } else {
          valueCell.className = "value";
          put(valueCell, longText(valueText(reading.value)));
          unitCell.textContent = unitText(reading.unit);
        }
      }
      row.readNote.textContent = "Read at " + clock(Date.now() / 1000) + ".";
    } catch (error) {
      if (row && row.readNote) row.readNote.textContent = "Could not read: " + problemText(error);
    }
    if (state.openDevice === id) scheduleRead(READ_EVERY_MS);
  }, delay);
}

// -- jobs and the audit log ------------------------------------------------------------------

// A snapshot replaces what was known of a job; only the fields that events leave out
// (who asked, and when) are kept from an earlier, fuller snapshot.
const JOB_ORIGIN = ["actor", "source", "created_at", "started_at", "finished_at"];

function storeJob(job) {
  const before = state.jobs.get(job.job_id) || {};
  const next = { ...job };
  for (const key of JOB_ORIGIN) if (next[key] === undefined && before[key] !== undefined) next[key] = before[key];
  state.jobs.set(job.job_id, next);
}

function upsertJob(job, render = true) {
  if (!job || !job.job_id) return;
  storeJob(job);
  if (render) debounce("render-jobs", 60, renderJobs);
  refreshToolJobs(job.job_id);
}

function patchJob(body) {
  const job = state.jobs.get(body.job_id);
  if (!job) {
    debounce("jobs", 300, refreshJobs);
    return;
  }
  if (body.progress !== undefined) job.progress = body.progress;
  if (body.message !== undefined) job.message = body.message;
  debounce("render-jobs", 60, renderJobs);
  refreshToolJobs(body.job_id);
}

function isActive(job) {
  return job.finished === false || (job.finished === undefined && ACTIVE_JOB.has(job.status));
}

function jobWhat(job) {
  if (job.kind === "protocol") return ["Protocol ", h("q", {}, longText(job.title || job.job_id))];
  return [h("code", {}, longText(job.device_id || "?")), " \u00b7 ", h("strong", {}, longText(job.command || job.kind || "?"))];
}

function statusWords(status) {
  const map = { pending_approval: "waiting for approval", succeeded: "done", queued: "queued", running: "running" };
  return map[status] || String(status || "unknown").replace(/_/g, " ");
}

function renderJobs() {
  const list = $("job-list");
  const jobs = [...state.jobs.values()];
  const when = (job) => Number(job.finished_at || job.started_at || job.created_at || 0);
  const active = jobs.filter(isActive).sort((a, b) => Number(b.created_at || 0) - Number(a.created_at || 0));
  const done = jobs.filter((job) => !isActive(job)).sort((a, b) => when(b) - when(a));
  const shown = [...active, ...done].slice(0, MAX_JOBS_SHOWN);
  keepFocus(list, () => {
    if (!shown.length) {
      put(list, h("p", { class: "empty", text: "No jobs yet. Jobs appear here when anyone asks the lab to act." }));
      return;
    }
    put(list, state.activeJobsNote ? h("p", { class: "muted", text: state.activeJobsNote }) : null, h("ul", { class: "jobs" }, shown.map(renderJob)));
  });
}

function renderJob(job) {
  const active = isActive(job);
  const status = String(job.status || "unknown");
  const progress = typeof job.progress === "number" ? Math.max(0, Math.min(1, job.progress)) : null;
  const cancellable = active && job.cancellable !== false;
  const unsafe = unsafeTexts(job.error);
  return h(
    "li",
    { class: "job status-" + status.replace(/[^a-z_]/g, "") + (active ? " active" : ""), "data-job-id": job.job_id },
    h("div", { class: "job-line" }, h("span", { class: "badge" }, statusWords(status)), h("span", { class: "job-what" }, jobWhat(job))),
    h(
      "div",
      { class: "job-line muted" },
      job.actor ? h("span", {}, "asked by ", longText(job.actor), job.source ? " via " + job.source : "") : null,
      job.created_at ? h("span", {}, " \u00b7 " + clock(job.created_at)) : null,
      typeof job.elapsed_s === "number" ? h("span", {}, " \u00b7 " + duration(job.elapsed_s)) : null,
      h("span", { class: "muted" }, " \u00b7 ", h("code", {}, longText(job.job_id))),
    ),
    progress !== null && active
      ? h(
          "div",
          { class: "job-progress" },
          h("progress", { max: "1", value: String(progress), "aria-label": "Progress of " + job.job_id }),
          h("span", {}, Math.round(progress * 100) + " %"),
        )
      : null,
    job.message ? h("p", { class: "job-message" }, longText(job.message)) : null,
    job.error && job.error.code === "stopped" && status === "cancelled"
      ? h("p", { class: "job-message" }, h("strong", { text: "Stopped: " }), longText(errorText(job.error)))
      : job.error
        ? h("p", { class: "job-error" }, icon("warning"), longText(errorText(job.error)))
        : null,
    unsafe.map((text) => h("p", { class: "bad" }, longText(text))),
    saveButton(job),
    cancellable
      ? h(
          "button",
          {
            class: "btn btn-quiet",
            type: "button",
            "data-focus-key": "cancel-" + job.job_id,
            "aria-label": "Cancel job " + job.job_id,
            on: { click: () => cancelJob(job.job_id) },
          },
          "Cancel",
        )
      : null,
  );
}

async function cancelJob(id) {
  try {
    const { data } = await api("POST", "/api/jobs/" + encodeURIComponent(id) + "/cancel", {});
    upsertJob(data);
    announce("Cancel sent for job " + id + (data.next ? ". " + data.next : "."));
  } catch (error) {
    announce("Job " + id + " was not cancelled: " + problemText(error), true);
  }
}

const AUDIT_FIELDS = ["protocol", "name", "approval", "outcome", "approver", "operator", "reason", "note", "error"];

function auditSummary(record) {
  const parts = [];
  if (record.device && record.command) parts.push(record.device + "." + record.command);
  else if (record.device) parts.push(String(record.device));
  for (const key of AUDIT_FIELDS) {
    const value = record[key];
    if (value === undefined || value === null || value === "") continue;
    parts.push(key + ": " + (typeof value === "object" ? errorText(value) : String(value)));
  }
  if (record.event === "estop.completed" && record.devices && typeof record.devices === "object") {
    const bad = Object.entries(record.devices).filter(([, v]) => !v || v.outcome !== "stopped");
    parts.push(bad.length ? "NOT CONFIRMED: " + bad.map(([k]) => k).join(", ") : "all devices stopped");
  }
  return parts.join(" \u00b7 ");
}

function renderAudit() {
  const list = $("audit-list");
  const records = state.audit.slice(-MAX_AUDIT_SHOWN);
  if (!records.length) {
    put(list, h("p", { class: "empty", text: "The audit log is empty." }));
    return;
  }
  const stick = list.scrollHeight - list.scrollTop - list.clientHeight < 40;
  put(
    list,
    h(
      "ol",
      { class: "audit" },
      records.map((record) =>
        h(
          "li",
          { class: "audit-" + String(record.event || "").replace(/[^a-z]/g, "-") },
          h("span", { class: "audit-time", text: clock(record.ts) }),
          h(
            "div",
            { class: "audit-body" },
            h("strong", { class: "audit-event" }, longText(record.event || "?")),
            record.actor ? h("span", { class: "audit-actor muted" }, " \u00b7 ", longText(record.actor)) : null,
            h("div", { class: "audit-summary" }, longText(auditSummary(record))),
          ),
        ),
      ),
    ),
  );
  if (stick) list.scrollTop = list.scrollHeight;
}

// -- saved automations -----------------------------------------------------------------------
//
// A saved automation is a protocol's steps kept under a name (a file next to the lab's
// configuration).  This page never runs one: "Run again" and "Modify" put the steps in front of
// the model as a chat message, and the model asks the lab through run_protocol, so every check
// and every approval applies as for any other request.

const AUTOMATION_NAME = /^[a-z0-9][a-z0-9_-]{0,62}$/;
const AUTOMATION_RULE = "Lower-case letters, digits, - and _, starting with a letter or a digit; at most 63 characters.";
// The first line of the text that hands saved steps back to a model (labmux.automations.handback_text).
const HANDBACK_LINE = /(^|\n)Saved automation "[^"\n]*" \(steps for run_protocol, JSON\):/;

function automationsAvailable() {
  return !!(state.session && state.session.automations);
}

function renderAutomationsFrame() {
  const a = state.automations;
  a.available = automationsAvailable();
  a.list = null;
  a.problem = "";
  a.confirmDelete = null;
  $("automations").hidden = !a.available;
  $("automations-status").textContent = "";
  if (a.dialog && a.dialog.el.open) a.dialog.el.close();
  if (a.available) refreshAutomations();
}

function refreshAutomations() {
  const a = state.automations;
  if (!a.available) return Promise.resolve();
  return api("GET", "/api/automations")
    .then(({ data }) => {
      a.list = Array.isArray(data.automations) ? data.automations : [];
      a.problem = "";
      renderAutomations();
    })
    .catch((error) => {
      if (error.status === 401) return;
      a.problem = "The saved automations could not be loaded: " + problemText(error);
      renderAutomations();
    });
}

// Why the chat cannot take the steps, or "" when it can.
function chatBlockedReason() {
  const chat = (state.session && state.session.chat) || {};
  return chat.available ? "" : String(chat.reason || "This console was started without a model.");
}

function savedWhen(value) {
  if (!value) return "";
  const date = new Date(String(value));
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString([], { hour12: false });
}

function renderAutomations() {
  const a = state.automations;
  const list = $("automation-list");
  const blocked = chatBlockedReason();
  keepFocus(list, () => {
    if (a.problem) {
      put(list, h("p", { class: "card-error", role: "alert", text: a.problem }));
      return;
    }
    if (a.list === null) {
      put(list, h("p", { class: "empty", text: "Loading saved automations\u2026" }));
      return;
    }
    if (!a.list.length) {
      put(list, h("p", { class: "empty", text: "No saved automations yet. Save a finished protocol from the chat or from Activity." }));
      return;
    }
    put(
      list,
      blocked ? h("p", { class: "muted" }, "Run again and Modify need the chat, which is not available here: ", longText(blocked)) : null,
      h("ul", { class: "automations-list" }, a.list.map((item) => automationEntry(item, blocked))),
    );
  });
}

function automationEntry(item, blocked) {
  const name = String(item.name || "");
  const steps = Number(item.step_count) || 0;
  const devices = Array.isArray(item.devices) ? item.devices.map(String) : [];
  const confirming = state.automations.confirmDelete === name;
  const key = (what) => what + "-" + name;
  return h(
    "li",
    { class: "automation", "data-automation": name },
    h("p", { class: "automation-name" }, h("strong", {}, longText(name))),
    item.description ? h("p", { class: "automation-description" }, longText(String(item.description))) : null,
    item.error ? h("p", { class: "job-error" }, icon("warning"), "This file cannot be used: ", longText(valueText(item.error))) : null,
    h(
      "p",
      { class: "muted" },
      steps + (steps === 1 ? " step" : " steps"),
      devices.length ? h("span", {}, " \u00b7 devices: ", longText(devices.join(", "))) : null,
      item.saved_at ? h("span", {}, " \u00b7 saved " + savedWhen(item.saved_at)) : null,
      item.saved_by ? h("span", {}, " by ", longText(String(item.saved_by))) : null,
    ),
    confirming
      ? h(
          "div",
          { class: "automation-actions", role: "group", "aria-label": "Confirm deleting " + name },
          h("span", {}, "Delete \u201c", longText(name), "\u201d? The file is removed; jobs already run are not affected. "),
          h("button", { class: "btn btn-stop", type: "button", "data-focus-key": key("yes"), on: { click: () => deleteAutomation(name) } }, "Yes, delete"),
          h("button", { class: "btn btn-quiet", type: "button", "data-focus-key": key("no"), on: { click: () => confirmDelete(null) } }, "Keep it"),
        )
      : h(
          "div",
          { class: "automation-actions" },
          h(
            "button",
            { class: "btn", type: "button", disabled: !!blocked, title: blocked || null, "data-focus-key": key("run"), "aria-label": "Run again: " + name, on: { click: () => runAgain(name) } },
            "Run again",
          ),
          h(
            "button",
            { class: "btn", type: "button", disabled: !!blocked, title: blocked || null, "data-focus-key": key("modify"), "aria-label": "Modify: " + name, on: { click: () => modifyAutomation(name) } },
            "Modify",
          ),
          h("button", { class: "btn btn-quiet", type: "button", "data-focus-key": key("delete"), "aria-label": "Delete: " + name, on: { click: () => confirmDelete(name) } }, "Delete"),
        ),
  );
}

function confirmDelete(name) {
  state.automations.confirmDelete = name;
  renderAutomations();
  const list = $("automation-list");
  const target = [...list.querySelectorAll("[data-focus-key]")].find((el) => el.dataset.focusKey === (name ? "no-" + name : ""));
  if (target) target.focus();
}

function automationStatus(text, urgent = false) {
  $("automations-status").textContent = text;
  announce(text, urgent);
}

async function deleteAutomation(name) {
  state.automations.confirmDelete = null;
  try {
    await api("DELETE", "/api/automations/" + encodeURIComponent(name), {});
    automationStatus("Deleted the saved automation \u201c" + name + "\u201d.");
  } catch (error) {
    automationStatus("\u201c" + name + "\u201d was not deleted: " + problemText(error), true);
  }
  await refreshAutomations();
}

// The saved steps as the text a model is given, and how many steps there are.
async function fetchHandback(name) {
  const { data } = await api("GET", "/api/automations/" + encodeURIComponent(name));
  const steps = Array.isArray(data.steps) ? data.steps.length : handbackStepCount(String(data.handback || ""));
  return { name, text: String(data.handback || ""), steps };
}

function handbackStepCount(text) {
  const match = /```json\n([\s\S]*?)\n```/.exec(text);
  if (!match) return null;
  try {
    const value = JSON.parse(match[1]);
    if (Array.isArray(value)) return value.length;
    if (value && Array.isArray(value.steps)) return value.steps.length;
  } catch {
    // Not JSON after all: the count is just not shown.
  }
  return null;
}

function stepsWords(count) {
  return count === null || count === undefined ? "steps" : count + (count === 1 ? " step" : " steps");
}

async function runAgain(name) {
  let handback;
  try {
    handback = await fetchHandback(name);
  } catch (error) {
    automationStatus("\u201c" + name + "\u201d could not be loaded: " + problemText(error), true);
    return;
  }
  const message = 'Run the saved automation "' + name + '" again: validate it with a dry run, show me the plan, then run it.\n\n' + handback.text;
  if (await postMessage(message)) {
    automationStatus("Sent \u201c" + name + "\u201d to the chat; the model validates it and asks before anything runs.");
    $("chat").scrollIntoView({ block: "start", behavior: prefersReducedMotion() ? "auto" : "smooth" });
  } else {
    automationStatus("\u201c" + name + "\u201d was not sent: " + state.chat.error.textContent, true);
  }
}

async function modifyAutomation(name) {
  const c = state.chat;
  let handback;
  try {
    handback = await fetchHandback(name);
  } catch (error) {
    automationStatus("\u201c" + name + "\u201d could not be loaded: " + problemText(error), true);
    return;
  }
  setAttachment(handback);
  c.input.value = 'Change the saved automation "' + name + '": ';
  c.input.focus();
  c.input.setSelectionRange(c.input.value.length, c.input.value.length);
  automationStatus("The steps of \u201c" + name + "\u201d are attached to your next chat message. Say what to change and send it.");
}

function setAttachment(attachment) {
  const c = state.chat;
  if (!c.attachmentEl) return;
  c.attachment = attachment;
  if (!attachment) {
    c.attachmentEl.hidden = true;
    put(c.attachmentEl);
    return;
  }
  c.attachmentEl.hidden = false;
  put(
    c.attachmentEl,
    h(
      "span",
      { class: "chip" },
      icon("flag"),
      "attached: ",
      longText(attachment.name),
      ", " + stepsWords(attachment.steps),
      h(
        "button",
        {
          class: "chip-remove",
          type: "button",
          "aria-label": "Remove the attached steps of " + attachment.name,
          on: {
            click: () => {
              setAttachment(null);
              c.input.focus();
            },
          },
        },
        "\u00d7",
      ),
    ),
    h("span", { class: "help", text: " These steps are sent after your message." }),
  );
}

// A person's message in the transcript: when it carries saved steps, their sentence and the steps folded away.
function userText(text) {
  const match = HANDBACK_LINE.exec(text);
  if (!match) return h("div", { class: "msg-text pre", text });
  const at = match.index + match[1].length;
  const sentence = text.slice(0, at).replace(/\s+$/, "");
  const steps = text.slice(at);
  return [
    sentence ? h("div", { class: "msg-text pre", text: sentence }) : null,
    h("details", { class: "saved-steps" }, h("summary", {}, "saved steps (" + (handbackStepCount(steps) ?? "?") + ")"), h("pre", {}, longText(steps))),
  ];
}

// -- saving a protocol job

function canSave(job) {
  return state.automations.available && job && job.kind === "protocol" && job.job_id && !isActive(job) && job.status !== "pending_approval";
}

function saveButton(job) {
  if (!canSave(job)) return null;
  return h(
    "button",
    {
      class: "btn btn-quiet btn-save",
      type: "button",
      "data-focus-key": "save-" + job.job_id,
      "aria-label": "Save job " + job.job_id + " as an automation",
      on: { click: () => openSaveDialog(job) },
    },
    "Save",
  );
}

function suggestName(title) {
  const slug = String(title || "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^[-_]+/, "")
    .slice(0, 63)
    .replace(/[-_]+$/, "");
  return AUTOMATION_NAME.test(slug) ? slug : "automation";
}

function buildSaveDialog() {
  const d = {};
  d.name = h("input", { id: "save-name", type: "text", maxlength: "63", autocomplete: "off", spellcheck: "false", "aria-describedby": "save-name-help" });
  d.description = h("input", { id: "save-description", type: "text", maxlength: "500", autocomplete: "off" });
  d.error = h("p", { class: "form-error", role: "alert" });
  d.replace = h("button", { class: "btn", type: "button", hidden: true, on: { click: () => submitSave(true) } }, "Replace it");
  d.submit = h("button", { class: "btn btn-primary", type: "submit" }, "Save");
  d.what = h("p", { class: "muted" });
  const form = h(
    "form",
    { class: "save-form", novalidate: true },
    h("h2", { id: "save-heading", text: "Save as an automation" }),
    d.what,
    h("div", { class: "field" }, h("label", { for: "save-name", text: "Name" }), d.name, h("p", { id: "save-name-help", class: "help", text: AUTOMATION_RULE })),
    h("div", { class: "field" }, h("label", { for: "save-description", text: "Description (optional)" }), d.description),
    d.error,
    h(
      "div",
      { class: "composer-actions" },
      d.submit,
      d.replace,
      h("button", { class: "btn btn-quiet", type: "button", on: { click: () => d.el.close() } }, "Cancel"),
    ),
  );
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    submitSave(false);
  });
  d.el = h("dialog", { class: "save-dialog", "aria-labelledby": "save-heading" }, form);
  document.body.append(d.el);
  return d;
}

function openSaveDialog(job) {
  const a = state.automations;
  if (!a.dialog) a.dialog = buildSaveDialog();
  const d = a.dialog;
  d.job = job;
  put(d.what, "The steps of ", h("q", {}, longText(job.title || job.job_id)), " (job ", h("code", {}, longText(job.job_id)), ") are saved; nothing runs.");
  d.name.value = suggestName(job.title);
  d.description.value = "";
  d.error.textContent = "";
  d.replace.hidden = true;
  if (!d.el.open) d.el.showModal();
  d.name.focus();
  d.name.select();
}

async function submitSave(replace) {
  const d = state.automations.dialog;
  const name = d.name.value.trim();
  d.error.textContent = "";
  d.replace.hidden = true;
  if (!AUTOMATION_NAME.test(name)) {
    d.error.textContent = "That name cannot be used. " + AUTOMATION_RULE;
    d.name.focus();
    return;
  }
  const body = { name, job_id: d.job.job_id };
  const description = d.description.value.trim();
  if (description) body.description = description;
  if (replace) body.replace = true;
  d.submit.disabled = true;
  try {
    const { data } = await api("POST", "/api/automations", body);
    d.el.close();
    automationStatus("Saved as \u201c" + (data.name || name) + "\u201d. It is listed under Saved automations.");
    await refreshAutomations();
  } catch (error) {
    if (error.status === 409) {
      d.error.textContent = "A saved automation is already called \u201c" + name + "\u201d. Choose another name, or replace it.";
      d.replace.hidden = false;
      d.replace.focus();
    } else {
      d.error.textContent = "Not saved: " + problemText(error);
      d.name.focus();
    }
  } finally {
    d.submit.disabled = false;
  }
}

// -- chat ------------------------------------------------------------------------------------

function renderChatFrame() {
  const box = $("chat-body");
  const chat = state.session.chat || {};
  if (!chat.available) {
    put(
      box,
      h(
        "div",
        { class: "chat-unavailable" },
        h("p", {}, h("strong", { text: "The chat is not available here. " }), longText(chat.reason || "This console was started without a model.")),
        h("p", { text: "What you can do:" }),
        h(
          "ul",
          {},
          // The remedies the server gives match the reason (--no-chat, a missing package, no credentials).
          (Array.isArray(chat.remedies) ? chat.remedies : []).map((remedy) => h("li", {}, longText(valueText(remedy)))),
          h("li", { text: "Or operate the lab from an MCP client; its requests still come to this page for your decision." }),
        ),
      ),
    );
    return;
  }
  const c = state.chat;
  // A fresh frame (after signing in again) has an empty transcript: open the chat anew.
  closeChatStream();
  c.current = null;
  c.listEl = h("ul", { class: "chat-list", "aria-label": "Conversations" });
  c.newButton = h("button", { class: "btn", type: "button", on: { click: () => newChat(true) } }, "New chat");
  c.closeButton = h("button", { class: "btn btn-quiet", type: "button", on: { click: closeCurrentChat } }, "Close this chat");
  c.transcript = h("div", { class: "transcript", role: "log", "aria-label": "Conversation with the model", "aria-live": "off", tabindex: "0" });
  c.statusEl = h("p", { class: "chat-status", role: "status" });
  c.input = h("textarea", { id: "composer-input", rows: "3", "aria-describedby": "composer-help", maxlength: String((state.session.console && state.session.console.max_message_chars) || 8000) });
  c.send = h("button", { class: "btn btn-primary", type: "submit" }, "Send");
  c.stop = h("button", { class: "btn btn-stop-turn", type: "button", hidden: true, on: { click: stopTurn } }, icon("pause"), "Stop the model");
  c.error = h("p", { class: "form-error", role: "alert" });
  c.attachmentEl = h("div", { class: "composer-attachment", hidden: true });
  c.attachment = null;
  const form = h(
    "form",
    { class: "composer", novalidate: true },
    h("label", { for: "composer-input", text: "Message to the model" }),
    c.input,
    c.attachmentEl,
    h("p", { id: "composer-help", class: "help", text: "Enter sends, Shift+Enter starts a new line. What the model asks to do that needs a decision appears above, under \u201cWaiting for your decision\u201d." }),
    c.error,
    h("div", { class: "composer-actions" }, c.send, c.stop),
  );
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    sendMessage();
  });
  c.input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.ctrlKey && !event.altKey && !event.metaKey && !event.isComposing) {
      event.preventDefault();
      sendMessage();
    }
  });
  put(box, h("div", { class: "chat-bar" }, h("nav", { "aria-label": "Conversations" }, c.listEl), h("div", { class: "chat-bar-actions" }, c.newButton, c.closeButton)), c.transcript, c.statusEl, form);
  renderChatList();
  renderTranscriptEmpty();
}

function refreshChats() {
  if (!state.session || !state.session.chat || !state.session.chat.available) return;
  quietly(
    api("GET", "/api/chats").then(({ data }) => {
      const c = state.chat;
      c.list = new Map((data.chats || []).map((chat) => [chat.chat_id, chat]));
      if (c.current && !c.list.has(c.current)) {
        closeChatStream();
        c.current = null;
        renderTranscriptEmpty();
      }
      if (!c.current && c.list.size) openChat([...c.list.keys()].pop());
      renderChatList();
    }),
  );
}

function chatSummary(summary) {
  if (!summary || !summary.chat_id || !state.chat.listEl) return;
  state.chat.list.set(summary.chat_id, summary);
  renderChatList();
}

function chatClosed(summary) {
  const c = state.chat;
  if (!summary || !summary.chat_id) return;
  c.list.delete(summary.chat_id);
  if (c.current === summary.chat_id) {
    closeChatStream();
    c.current = null;
    renderTranscriptEmpty("This chat was closed.");
  }
  if (c.listEl) renderChatList();
}

function renderChatList() {
  const c = state.chat;
  if (!c.listEl) return;
  keepFocus(c.listEl, () =>
    put(
      c.listEl,
      [...c.list.values()].map((chat, index) =>
        h(
          "li",
          {},
          h(
            "button",
            {
              class: "chat-tab" + (chat.chat_id === c.current ? " current" : ""),
              type: "button",
              "aria-current": chat.chat_id === c.current ? "true" : null,
              "data-focus-key": "chat-" + chat.chat_id,
              on: { click: () => openChat(chat.chat_id) },
            },
            clipText(chat.title || "Chat " + (index + 1)),
            chat.busy ? h("span", { class: "busy" }, " (working)") : null,
          ),
        ),
      ),
    ),
  );
  c.closeButton.hidden = !c.current;
  const current = c.current ? c.list.get(c.current) : null;
  setBusy(!!(current && current.busy));
}

function setBusy(busy) {
  const c = state.chat;
  if (!c.stop) return;
  c.stop.hidden = !busy;
  c.send.setAttribute("aria-disabled", busy ? "true" : "false");
  c.statusEl.textContent = busy ? "The model is working. Stop the model ends its turn; jobs it started keep running." : "";
}

function renderTranscriptEmpty(text) {
  const c = state.chat;
  if (!c.transcript) return;
  put(c.transcript, h("p", { class: "empty", text: text || "No conversation yet. Write a message below to start one." }));
  c.tools.clear();
  c.bubble = null;
  c.thinking = null;
  c.nextIndex = 0;
}

async function newChat(focus) {
  const c = state.chat;
  try {
    const { data } = await api("POST", "/api/chats", {});
    c.list.set(data.chat_id, data);
    openChat(data.chat_id);
    if (focus) c.input.focus();
    return data.chat_id;
  } catch (error) {
    c.error.textContent = "No new chat: " + problemText(error);
    return null;
  }
}

async function closeCurrentChat() {
  const c = state.chat;
  if (!c.current) return;
  const id = c.current;
  try {
    await api("DELETE", "/api/chats/" + encodeURIComponent(id), {});
    chatClosed({ chat_id: id });
  } catch (error) {
    c.error.textContent = "Not closed: " + problemText(error);
  }
}

function closeChatStream() {
  const c = state.chat;
  clearTimeout(c.retry);
  if (c.stream) c.stream.stop();
  c.stream = null;
}

function openChat(id) {
  const c = state.chat;
  if (c.current === id && c.stream) return;
  closeChatStream();
  c.current = id;
  c.closed = false;
  put(c.transcript);
  c.tools.clear();
  c.bubble = null;
  c.thinking = null;
  c.nextIndex = 0;
  renderChatList();
  connectChat(id);
}

function connectChat(id) {
  const c = state.chat;
  const stream = new EventStream(
    "/api/chats/" + encodeURIComponent(id) + "/events?after=" + c.nextIndex,
    {
      onEvent: (event) => {
        if (c.stream === stream) chatEntry(event.type, event.data || {});
      },
      onEnd: ({ status }) => {
        if (c.stream !== stream || c.closed) return;
        if (status === 401) return signedOut();
        if (status === 404) return chatClosed({ chat_id: id });
        c.retry = setTimeout(() => {
          if (c.current === id && c.stream === stream) connectChat(id);
        }, 1500);
      },
    },
    ((state.session.console && state.session.console.heartbeat_s) || 15) * 2500 + 5000,
  );
  c.stream = stream;
  stream.start();
}

function nearBottom(el) {
  return el.scrollHeight - el.scrollTop - el.clientHeight < 80;
}

function chatEntry(type, entry) {
  const c = state.chat;
  const box = c.transcript;
  const stick = nearBottom(box);
  if (typeof entry.index === "number") {
    if (entry.index < c.nextIndex) return; // already shown (a reconnect replays from where it was)
    c.nextIndex = entry.index + 1;
  }
  const empty = box.querySelector(":scope > .empty");
  if (empty && type !== "hello") empty.remove();
  switch (type) {
    case "hello":
      if (entry.chat) chatSummary(entry.chat);
      break;
    case "truncated":
      c.nextIndex = Math.max(c.nextIndex, Number(entry.first_index) || 0);
      box.append(note("info", (entry.dropped || "Some") + " earlier entries are no longer kept; a conversation keeps its latest 5000."));
      break;
    case "user_message":
      c.bubble = null;
      c.thinking = null;
      box.append(
        h(
          "div",
          { class: "msg msg-user" },
          h("p", { class: "msg-who" }, longText(entry.operator || "operator"), entry.ts ? h("span", { class: "muted", text: " \u00b7 " + clock(entry.ts) }) : null),
          userText(String(entry.text || "")),
        ),
      );
      break;
    case "text_delta":
      if (!c.bubble) {
        c.bubbleText = h("div", { class: "msg-text pre" });
        const current = c.list.get(c.current);
        c.bubble = h("div", { class: "msg msg-model" }, h("p", { class: "msg-who" }, "Model", current && current.model ? h("span", { class: "muted" }, " \u00b7 ", longText(current.model)) : null), c.bubbleText);
        box.append(c.bubble);
      }
      c.bubbleText.append(String(entry.text || ""));
      break;
    case "thinking_delta":
      if (!c.thinking) {
        c.thinkingText = h("div", { class: "pre" });
        c.thinking = h("details", { class: "thinking" }, h("summary", {}, "The model's reasoning"), c.thinkingText);
        box.append(c.thinking);
      }
      c.thinkingText.append(String(entry.text || ""));
      break;
    case "reply_discarded":
      if (c.bubble) c.bubble.classList.add("discarded");
      box.append(note("warning", "The model's reply above was withdrawn: " + valueText(entry.reason) + "."));
      c.bubble = null;
      c.thinking = null;
      break;
    case "tool_started":
      c.bubble = null;
      c.thinking = null;
      box.append(toolStarted(entry));
      break;
    case "tool_finished":
      toolFinished(entry);
      break;
    case "notice":
      box.append(note(entry.level, valueText(entry.text)));
      if (entry.level === "error") announce("Error in the chat: " + entry.text, true);
      break;
    case "turn_finished":
      c.bubble = null;
      c.thinking = null;
      turnFinished(entry);
      break;
    case "closed":
      c.closed = true;
      closeChatStream();
      box.append(note("info", "This chat was closed."));
      break;
    default:
      box.append(h("details", { class: "entry-unknown" }, h("summary", {}, "Entry: ", longText(type)), h("pre", {}, longText(prettyJson(entry)))));
  }
  if (stick) box.scrollTop = box.scrollHeight;
}

function note(level, text) {
  const lvl = ["info", "warning", "error"].includes(level) ? level : "info";
  const label = { info: "Note: ", warning: "Warning: ", error: "ERROR: " }[lvl];
  return h(
    "div",
    { class: "note note-" + lvl + (String(text).includes(UNSAFE_MARK) ? " unsafe" : ""), role: lvl === "error" ? "alert" : null },
    icon(lvl === "info" ? "dot" : "warning"),
    h("p", {}, h("strong", { text: label }), h("span", { class: "pre", text: String(text) })),
  );
}

function toolTarget(args) {
  if (!args || typeof args !== "object") return "";
  if (args.device_id && args.command) return args.device_id + " \u00b7 " + args.command;
  if (args.name && Array.isArray(args.steps)) return "\u201c" + args.name + "\u201d (" + args.steps.length + " steps)";
  return String(args.device_id || args.job_id || args.name || "");
}

function toolStarted(entry) {
  const c = state.chat;
  const tool = { entry, args: entry.arguments || {}, finished: null };
  tool.state = h("span", { class: "tool-state running" }, icon("hourglass"), "running\u2026");
  tool.wait = h("div", { class: "tool-wait", hidden: true });
  tool.result = h("div", { class: "tool-result" });
  tool.job = h("div", { class: "tool-job" });
  tool.el = h(
    "details",
    { class: "tool" },
    h(
      "summary",
      {},
      h("span", { class: "tool-name" }, longText(entry.name || "tool")),
      " ",
      h("span", { class: "tool-target" }, longText(toolTarget(tool.args))),
      " ",
      tool.state,
    ),
    h("p", { class: "muted", text: "Arguments:" }),
    h("pre", {}, longText(prettyJson(tool.args))),
    tool.result,
  );
  c.tools.set(entry.call_id, tool);
  refreshToolWaits();
  return h("div", { class: "tool-box" }, tool.el, tool.job, tool.wait);
}

function toolFinished(entry) {
  const c = state.chat;
  let tool = c.tools.get(entry.call_id);
  if (!tool) {
    c.transcript.append(toolStarted({ call_id: entry.call_id, name: entry.name, arguments: {} }));
    tool = c.tools.get(entry.call_id);
  }
  tool.finished = entry;
  const data = entry.data && typeof entry.data === "object" ? entry.data : { value: entry.data };
  const error = data.error && typeof data.error === "object" ? data.error : null;
  const code = error ? String(error.code || "") : "";
  const parts = [];
  const agentOwn = error && !own(data, "job_id") && (NOT_RUN_CODES.has(code) || NO_RESULT_CODES.has(code));
  if (agentOwn) {
    const label = NOT_RUN_CODES.has(code) ? "not run" : "no result";
    tool.state.className = "tool-state notrun";
    put(tool.state, icon("pause"), label);
    parts.push(h("p", { class: "muted" }, label[0].toUpperCase() + label.slice(1) + " (" + code + "): ", longText(errorText(error))));
  } else if (error && code === "stopped" && data.status === "cancelled") {
    // Ended by its stop (a stop command, the instrument's stop key): nothing went wrong.
    tool.state.className = "tool-state notrun";
    put(tool.state, icon("check"), "stopped");
    parts.push(h("p", {}, h("strong", { text: "Stopped: " }), longText(errorText(error))));
  } else if (entry.is_error || error) {
    tool.state.className = "tool-state error";
    put(tool.state, icon("cross"), "error");
    parts.push(h("p", { class: "bad" }, h("strong", { text: "Error" + (code ? " (" + code + ")" : "") + ": " }), longText(errorText(error) || "the tool reported an error")));
    if (error && error.hint) parts.push(h("p", { class: "hint" }, "Hint: ", longText(String(error.hint))));
  } else {
    tool.state.className = "tool-state ok";
    put(tool.state, icon("check"), "ok");
  }
  if (data.replayed === true) parts.push(h("p", { class: "muted", text: REPLAYED_TEXT }));
  if (data.duplicate_of_pending === true) parts.push(h("p", { class: "muted", text: DUPLICATE_TEXT }));
  const deviceStop = error && error.details && error.details.device_stop;
  if (deviceStop) parts.push(h("div", { class: "unsafe-box", role: "alert" }, h("strong", { text: "Device stop: " }), h("pre", {}, longText(prettyJson(deviceStop)))));
  for (const text of unsafeTexts(data)) parts.push(h("p", { class: "unsafe-box", role: "alert" }, icon("warning"), longText(text)));
  parts.push(h("p", { class: "muted", text: "What the lab answered:" }), h("pre", {}, longText(prettyJson(entry.data))));
  put(tool.result, parts);
  if (deviceStop || unsafeTexts(data).length) tool.el.open = true;
  tool.jobId = data.job_id || (error && error.details && error.details.job_id) || null;
  refreshToolJobs(tool.jobId);
  refreshToolWaits();
}

function refreshToolJobs(jobId) {
  if (!jobId) return;
  for (const tool of state.chat.tools.values()) {
    if (tool.jobId !== jobId) continue;
    const job = state.jobs.get(jobId) || (tool.finished && tool.finished.data) || {};
    const progress = typeof job.progress === "number" ? Math.round(Math.max(0, Math.min(1, job.progress)) * 100) + " %" : "";
    put(
      tool.job,
      h(
        "p",
        { class: "tool-job-line" },
        "Job ",
        h("code", {}, longText(jobId)),
        ": ",
        h("strong", {}, statusWords(job.status)),
        progress ? " \u00b7 " + progress : "",
        job.message ? h("span", { class: "muted" }, " \u00b7 ", longText(job.message)) : null,
      ),
      tool.entry && tool.entry.name === "run_protocol" ? saveButton({ kind: "protocol", ...job, job_id: jobId }) : null,
    );
  }
  refreshToolWaits();
}

function findCard(tool) {
  const args = tool.args || {};
  const jobId = tool.jobId;
  for (const card of pendingCards()) {
    const req = card.req;
    if (jobId && req.job_id === jobId) return card;
    if (req.source !== "web-chat" || tool.finished) continue;
    const items = Array.isArray(req.items) ? req.items : [];
    if (req.kind === "protocol" && args.name && req.title === args.name) return card;
    if (req.kind !== "protocol" && items.some((item) => item.device_id === args.device_id && item.command === args.command)) return card;
  }
  return null;
}

function refreshToolWaits() {
  for (const tool of state.chat.tools.values()) {
    const job = tool.jobId ? state.jobs.get(tool.jobId) : null;
    const waiting = job ? job.status === "pending_approval" : !tool.finished;
    const card = waiting ? findCard(tool) : null;
    if (!card) {
      tool.wait.hidden = true;
      tool.waitFor = null;
      continue;
    }
    if (tool.waitFor === card.id && !tool.wait.hidden) continue;
    tool.waitFor = card.id;
    tool.wait.hidden = false;
    put(
      tool.wait,
      h(
        "button",
        {
          class: "btn btn-wait",
          type: "button",
          on: {
            click: () => {
              const target = state.cards.get(card.id);
              if (!target) return;
              target.el.scrollIntoView({ block: "start", behavior: prefersReducedMotion() ? "auto" : "smooth" });
              target.deny.focus({ preventScroll: true });
            },
          },
        },
        icon("flag"),
        "Waiting for your approval above - show the request",
      ),
    );
  }
}

function turnFinished(entry) {
  const c = state.chat;
  const stop = String(entry.stop || "end");
  const words = {
    end: null,
    interrupted: "The turn was interrupted. Jobs already started keep running; see Activity.",
    limit: "The turn reached a limit of this console and ended.",
    max_tokens: "The model's reply was cut off at its length limit.",
    refusal: "The model declined to continue.",
    context_full: "The conversation is too long for the model. Start a new chat.",
    error: "The turn ended with an error.",
  };
  const text = Object.prototype.hasOwnProperty.call(words, stop) ? words[stop] : "The turn ended: " + stop + ".";
  if (text) c.transcript.append(note(stop === "error" ? "error" : "warning", text));
  c.transcript.append(h("p", { class: "turn-end", text: "End of the model's turn" + (entry.model ? " (" + entry.model + ")" : "") }));
  const current = c.list.get(c.current);
  if (current) current.busy = false;
  setBusy(false);
  renderChatList();
  announce("The model's turn ended" + (text ? ": " + text : "."));
}

async function sendMessage() {
  const c = state.chat;
  const typed = c.input.value;
  c.error.textContent = "";
  if (!typed.trim()) {
    c.error.textContent = "Write a message first.";
    return;
  }
  // Steps attached by "Modify" go with the message, after what the person wrote.
  const attachment = c.attachment;
  const text = attachment ? typed.replace(/\s+$/, "") + "\n\n" + attachment.text : typed;
  if (await postMessage(text)) {
    c.input.value = "";
    if (c.attachment === attachment) setAttachment(null);
  }
}

// Send one message to the current chat (a new one if none is open); true when the chat took it.
async function postMessage(text) {
  const c = state.chat;
  c.error.textContent = "";
  // Whether a turn is still running is the server's to say (409 chat_busy); this page's idea of it may lag.
  const id = c.current || (await newChat(false));
  if (!id) return false;
  try {
    await api("POST", "/api/chats/" + encodeURIComponent(id) + "/messages", { text });
    const summary = c.list.get(id);
    if (summary) summary.busy = true;
    setBusy(true);
    renderChatList();
    return true;
  } catch (error) {
    c.error.textContent = "Not sent: " + problemText(error);
    return false;
  }
}

async function stopTurn() {
  const c = state.chat;
  if (!c.current) return;
  try {
    const { data } = await api("POST", "/api/chats/" + encodeURIComponent(c.current) + "/stop", {});
    if (!data.stopped) setBusy(false);
  } catch (error) {
    c.error.textContent = "Not stopped: " + problemText(error);
  }
}

boot();
