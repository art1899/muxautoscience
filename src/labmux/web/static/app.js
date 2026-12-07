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
//
// The layout follows a chat: a header with the emergency stop and the
// SIMULATED / REAL HARDWARE marker (never folded away), a sidebar with the
// conversations and the saved automations, the conversation in the middle,
// and the Lab panel (devices, activity, audit log) on the right.  A request
// that the conversation in view caused appears in it, under the tool call
// that is waiting for it; any other request appears in the tray above the
// message box.  Either way it is the same card, with the same rules.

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
import { renderMarkdown } from "./markdown.js";
import { EventStream } from "./sse.js";

const $ = (id) => document.getElementById(id);
const NAME_KEY = "labmux.operator";
const THEME_KEY = "labmux.theme";
const LAYOUT_KEY = "labmux.layout";
// The Lab panel is a drawer over the conversation below this width, the sidebar below the next.
const WIDE_LAB = window.matchMedia("(min-width: 1100px)");
const WIDE_SIDE = window.matchMedia("(min-width: 760px)");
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
// What the line beside Deny and Approve says about Approve.  The longest of them sizes that line
// (see whyLine): what it says must never change the card's height.
const WHY = {
  sending: "Sending your decision\u2026",
  highRisk: "High risk: Approve becomes available a moment after the request appears. Read it first.",
  moved: "This request has just appeared or moved on the page: Approve is available in a moment. Check that it is the one you mean.",
  ready: "Approve lets the lab run exactly what is shown above.",
  broken: "This page cannot display the request, so it cannot be approved here.",
};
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
    stick: true,
  },
  automations: { available: false, list: null, problem: "", confirmDelete: null, dialog: null },
  // Folded on a wide window (remembered), open as a drawer on a narrow one (not remembered).
  layout: { sideFolded: false, labFolded: false, sideOpen: false, labOpen: false },
  watcher: null,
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
  $("toggle-sidebar").hidden = true;
  $("toggle-lab").hidden = true;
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
  $("toggle-sidebar").hidden = false;
  $("toggle-lab").hidden = false;
  $("operator-name").textContent = session.operator;
  $("lab-name").textContent = session.lab.name;
  renderLayout();
  renderMode();
  renderChatFrame();
  renderAutomationsFrame();
  updateTitle();
  connectEvents();
}

// -- the frame: header, emergency stop, keyboard, sidebar, Lab panel, theme -------------------

function wireFrame() {
  $("signin-form").addEventListener("submit", signIn);
  $("sign-out").addEventListener("click", signOut);
  $("estop").addEventListener("click", () => engageEstop("EMERGENCY STOP pressed on the operator console"));
  $("approvals-count").addEventListener("click", focusFirstCard);
  document.querySelector(".skip-link").addEventListener("click", (event) => {
    event.preventDefault();
    focusApprovals();
  });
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
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !event.defaultPrevented && !document.querySelector("dialog[open]")) {
      const layout = state.layout;
      if (layout.sideOpen || layout.labOpen) closeDrawers(true);
    }
  });
  setInterval(tick, 1000);
  // Everything that can move an Approve button on the screen: the layout above or inside the
  // cards changing (the header, the notices, the tray, the conversation), anything being
  // scrolled, the window being resized.
  // (Only content that arrives keeps the conversation at its end - see toLatest - never a change
  // of size: a card whose own lines change must not scroll itself away and back.)
  if (window.ResizeObserver) {
    state.watcher = new ResizeObserver(notePlaces);
    for (const id of ["top", "notices", "approval-cards", "chat-body"]) state.watcher.observe($(id));
  }
  window.addEventListener("scroll", notePlaces, { capture: true, passive: true });
  window.addEventListener("resize", notePlaces);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state.openDevice) scheduleRead(0);
  });

  // The sidebar and the Lab panel fold on a wide window, and open as drawers on a narrow one.
  put($("toggle-sidebar"), icon("sidebar"));
  put($("toggle-lab"), icon("panel"), "Lab");
  put($("close-lab"), icon("cross"));
  put($("new-chat"), icon("plus"), "New chat");
  $("new-chat").addEventListener("click", () => newChat(true));
  $("toggle-sidebar").addEventListener("click", toggleSidebar);
  $("toggle-lab").addEventListener("click", toggleLab);
  $("close-lab").addEventListener("click", () => closeDrawers(true));
  $("scrim").addEventListener("click", () => closeDrawers(true));
  WIDE_LAB.addEventListener("change", renderLayout);
  WIDE_SIDE.addEventListener("change", renderLayout);
  const remembered = stored(LAYOUT_KEY) || "";
  state.layout.sideFolded = remembered.split(" ").includes("side-folded");
  state.layout.labFolded = remembered.split(" ").includes("lab-folded");
  renderLayout();

  // The Lab panel's tabs: Devices, Activity, Audit log.
  for (const tab of LAB_TABS) {
    const button = $("tab-" + tab);
    button.addEventListener("click", () => selectTab(tab));
    button.addEventListener("keydown", (event) => {
      const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
      if (!step) return;
      event.preventDefault();
      selectTab(LAB_TABS[(LAB_TABS.indexOf(tab) + step + LAB_TABS.length) % LAB_TABS.length], true);
    });
  }

  // The theme: as the system says, or light, or dark (remembered by this browser).
  for (const button of document.querySelectorAll("[data-theme-choice]")) {
    button.addEventListener("click", () => {
      store(THEME_KEY, button.dataset.themeChoice);
      applyTheme(button.dataset.themeChoice);
    });
  }
  applyTheme(stored(THEME_KEY) || "system");
}

const LAB_TABS = ["devices", "activity", "audit"];

function stored(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function store(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // A browser that keeps nothing (private mode, storage turned off): the choice lasts this visit.
  }
}

function applyTheme(choice) {
  const root = document.documentElement;
  if (choice === "light" || choice === "dark") root.dataset.theme = choice;
  else delete root.dataset.theme;
  for (const button of document.querySelectorAll("[data-theme-choice]")) {
    button.setAttribute("aria-pressed", button.dataset.themeChoice === (choice === "light" || choice === "dark" ? choice : "system") ? "true" : "false");
  }
}

function selectTab(name, focus = false) {
  for (const tab of LAB_TABS) {
    const on = tab === name;
    $("tab-" + tab).setAttribute("aria-selected", on ? "true" : "false");
    $(tab).hidden = !on;
  }
  if (focus) $("tab-" + name).focus();
}

function renderLayout() {
  const layout = state.layout;
  const sideDrawer = !WIDE_SIDE.matches;
  const labDrawer = !WIDE_LAB.matches;
  if (!sideDrawer) layout.sideOpen = false;
  if (!labDrawer) layout.labOpen = false;
  const shell = $("main");
  shell.classList.toggle("side-folded", layout.sideFolded);
  shell.classList.toggle("lab-folded", layout.labFolded);
  shell.classList.toggle("side-open", layout.sideOpen);
  shell.classList.toggle("lab-open", layout.labOpen);
  const sideShown = sideDrawer ? layout.sideOpen : !layout.sideFolded;
  const labShown = labDrawer ? layout.labOpen : !layout.labFolded;
  const sideButton = $("toggle-sidebar");
  sideButton.setAttribute("aria-expanded", sideShown ? "true" : "false");
  sideButton.setAttribute("aria-label", sideShown ? "Hide the sidebar" : "Show the sidebar");
  sideButton.title = sideShown ? "Hide the sidebar" : "Show the sidebar";
  const labButton = $("toggle-lab");
  labButton.setAttribute("aria-expanded", labShown ? "true" : "false");
  labButton.title = labShown ? "Hide the Lab panel" : "Show the Lab panel";
  $("scrim").hidden = !(layout.sideOpen || layout.labOpen);
  // What an open drawer covers takes no focus and no clicks; the header (the emergency stop) stays.
  $("conversation").inert = layout.sideOpen || layout.labOpen;
  $("sidebar").inert = layout.labOpen;
  $("lab").inert = layout.sideOpen;
}

function toggleSidebar() {
  const layout = state.layout;
  if (WIDE_SIDE.matches) {
    layout.sideFolded = !layout.sideFolded;
    rememberLayout();
  } else {
    layout.sideOpen = !layout.sideOpen;
    if (layout.sideOpen) layout.labOpen = false;
  }
  renderLayout();
  if (layout.sideOpen) {
    const first = $("new-chat").hidden ? $("sidebar").querySelector("button, summary") : $("new-chat");
    if (first) first.focus();
  }
}

function toggleLab() {
  const layout = state.layout;
  if (WIDE_LAB.matches) {
    layout.labFolded = !layout.labFolded;
    rememberLayout();
  } else {
    layout.labOpen = !layout.labOpen;
    if (layout.labOpen) layout.sideOpen = false;
  }
  renderLayout();
  if (layout.labOpen) $("lab").querySelector("[role=tab][aria-selected=true]").focus();
}

function rememberLayout() {
  const layout = state.layout;
  store(LAYOUT_KEY, [layout.sideFolded ? "side-folded" : "", layout.labFolded ? "lab-folded" : ""].join(" ").trim());
}

// Close whichever drawer is open; with `refocus`, the focus goes back to the button that opened it.
function closeDrawers(refocus = false) {
  const layout = state.layout;
  const was = layout.sideOpen ? "toggle-sidebar" : layout.labOpen ? "toggle-lab" : null;
  if (!was) return;
  layout.sideOpen = false;
  layout.labOpen = false;
  renderLayout();
  if (refocus) $(was).focus();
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
  put(el, words[kind] || kind);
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
  // On the screen "2 waiting for you"; read out (and in the page's text) "2 requests waiting for you".
  put(count, String(pending), h("span", { class: "sr-only" }, pending === 1 ? " request" : " requests"), " waiting", h("span", { class: "pill-long" }, " for you"));
  $("approvals-empty").hidden = pending > 0 || state.cards.size > 0 || !!state.approvalsProblem;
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
      renderStarters();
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
  updateTray();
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
  // In the conversation, under the tool call that asked, when this page can tell which one did;
  // in the tray above the message box otherwise.
  $("approval-cards").append(card.el);
  refreshToolWaits();
  updateApprove(card);
  tick();
  updateTitle();
  // Deny is the default: if nothing else has the focus, it goes there.
  if (!document.activeElement || document.activeElement === document.body) card.deny.focus();
  // The wait before Approve (1.5 s for high risk, or what the lab asks) is time for a person to
  // read the card: it starts when the card can be seen - once this is done and the browser draws
  // it - not when this page began to build it.  Building and placing a card takes a moment, and
  // on a slow computer long enough to eat into that time.
  card.readyAt += performance.now() - now;
  updateApprove(card);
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
  card.heading = "A request is waiting that this page cannot display";
  card.comment = h("textarea", { hidden: true, "aria-hidden": "true", tabindex: "-1" });
  card.timer = h("span", { class: "timer", role: "timer" });
  card.error = h("p", { class: "card-error", role: "alert" });
  card.why = h("p", { class: "approve-why" });
  card.deny = h("button", { class: "btn btn-deny", type: "button", on: { click: () => decide(card, false) } }, icon("cross"), "Deny");
  card.approve = h("button", { class: "btn btn-approve", type: "button", hidden: true, "aria-disabled": "true" }, "Approve");
  card.outcome = h("p", { class: "card-outcome", role: "status", tabindex: "-1", hidden: true });
  card.el = h(
    "article",
    { class: "card risk-high broken", "data-approval-id": id },
    h("div", { class: "card-head" }, h("h3", {}, icon("warning"), card.heading)),
    h(
      "div",
      { class: "card-body" },
      h(
        "p",
        { class: "card-error" },
        "Request ",
        h("code", {}, shown(id)),
        " is waiting for a decision, but this page failed to draw it, so it cannot be approved here. Deny it, or let it expire: nothing of it runs without an approval.",
      ),
      h("p", { class: "card-meta" }, card.timer),
    ),
    card.error,
    h("div", { class: "card-actions" }, whyLine(card.why), card.deny),
    card.outcome,
  );
  return card;
}

// The permission prompt.  It says who asks for what, then every step on one line with every
// parameter value as it will run (the units and allowed ranges one click away), what the
// instrument itself says, the reasons a person is asked, the checks, a comment, and Deny and
// Approve.  Nothing on it is less than the console showed before; most of it is just closer.
function buildCard(req, now) {
  const id = String(req.approval_id);
  const items = Array.isArray(req.items) ? req.items : [];
  const risk = String(req.max_risk || "unknown").replace(/[^a-z_]/g, "");
  const simulatedAll = items.length > 0 && items.every((item) => item.simulated === true);
  const headingId = "card-" + id.replace(/[^A-Za-z0-9_-]/g, "_");
  const protocol = req.kind === "protocol";
  const plan = protocol && Array.isArray(req.plan) ? req.plan : [];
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

  const asker = visible(String(req.actor || "unknown"));
  card.heading = protocol
    ? asker + " asks to run a protocol of " + (plan.length ? plan.length : items.length) + " steps"
    : items.length
      ? asker + " asks to run " + visible(String(items[0].command)) + " on " + visible(String(items[0].device_name || items[0].device_id))
      : asker + " asks: " + visible(String(req.title || id));

  const devices = [...new Map(items.map((item) => [item.device_id, item])).values()];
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

  const body = [facts];
  if (protocol) {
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

  if (protocol && plan.length) {
    // Every step of the plan, in order, on one line each: the line exactly as the lab wrote it
    // (parts of it are the requester's - a text parameter, a note on the step - so nothing is
    // read out of it and no part of it is shown as if labmux had said it).  Which steps need the
    // approval is what the request's items say (those with reasons), never the text of a line.
    const flagged = new Set(
      items.filter((item) => item.step && Array.isArray(item.reasons) && item.reasons.length).map((item) => Number(item.step)),
    );
    const byStep = new Map(items.filter((item) => item.step).map((item) => [Number(item.step), item]));
    const list = h("ol", { class: "plan steps" });
    plan.forEach((line, index) => {
      list.append(renderStep({ number: index + 1, line, item: byStep.get(index + 1) || null, flagged: flagged.has(index + 1) }));
    });
    // An item that is not a line of the plan (it should not happen) is still shown, whole.
    const extra = items.filter((item) => !(Number(item.step) >= 1 && Number(item.step) <= plan.length));
    body.push(h("h4", { text: "The whole plan, in order" }), list);
    if (extra.length) {
      body.push(h("ul", { class: "steps" }, extra.map((item) => renderStep({ number: item.step || null, line: item.call || "", item, flagged: true }))));
    }
  } else {
    body.push(
      h("h4", { text: "What will run" }),
      h(
        protocol ? "ol" : "ul",
        { class: "steps" + (protocol ? " plan" : "") },
        items.map((item) => renderStep({ number: protocol ? item.step || null : null, line: item.call || "", item, flagged: false, single: !protocol })),
      ),
    );
  }

  const reasons = [...new Set([...(req.reasons || [])].map(String))];
  if (reasons.length) body.push(h("h4", { text: "Why you are asked" }), h("ul", { class: "reasons" }, reasons.map((reason) => h("li", {}, shown(reason)))));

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
  body.push(checks);

  const commentId = headingId + "-comment";
  card.comment = h("textarea", { id: commentId, rows: "1", maxlength: "500" });
  body.push(h("div", { class: "field comment" }, h("label", { for: commentId, text: "Comment (optional, recorded with your decision)" }), card.comment));

  card.timer = h("span", { class: "timer", role: "timer" });
  body.push(
    h(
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
    ),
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
  card.outcome = h("p", { class: "card-outcome", role: "status", tabindex: "-1", hidden: true });

  card.el = h(
    "article",
    { class: "card risk-" + risk, "aria-labelledby": headingId, "data-approval-id": id },
    h(
      "div",
      { class: "card-head" },
      h("h3", { id: headingId }, icon(risk === "high" ? "warning" : "flag"), longText(card.heading)),
      h(
        "div",
        { class: "card-badges" },
        h("span", { class: "risk-badge risk-" + risk }, icon(risk === "high" ? "warning" : "flag"), riskWords(risk)),
        h("span", { class: "mode-tag " + (simulatedAll ? "mode-sim" : "mode-real") }, icon(simulatedAll ? "sim" : "warning"), simulatedAll ? "SIMULATED" : "REAL HARDWARE"),
      ),
    ),
    h("div", { class: "card-body" }, body),
    card.error,
    // Why Approve is (not yet) available sits beside the buttons, so that its changing does not
    // change the card's height - and so does not move the buttons.
    h("div", { class: "card-actions" }, whyLine(card.why), card.deny, card.approve),
    card.outcome,
  );
  return card;
}

// One step of a request: its line (every parameter value as it will run), its risk, whether it is
// a reason for asking, and under it what the instrument says, when it starts, why it needs the
// approval - and, one click away, the parameter table with units and allowed ranges.
function renderStep({ number, line, item, flagged, single = false }) {
  const risk = item ? String(item.risk || "unknown").replace(/[^a-z_]/g, "") : "";
  const tags = [];
  if (item && !single) tags.push(h("span", { class: "risk-badge small risk-" + risk }, visible(riskWords(item.risk))));
  if (flagged) tags.push(h("span", { class: "flag" }, icon("flag"), "needs approval"));
  return h(
    "li",
    { class: flagged ? "flagged" : null },
    h(
      "div",
      { class: "step-line" },
      number !== null && number !== undefined ? h("span", { class: "step-no" }, visible(number)) : null,
      h("code", { class: "step-call" }, shown(line)),
      tags.length ? h("span", { class: "step-tags" }, tags) : null,
    ),
    item ? stepDetails(item, single) : null,
  );
}

function stepDetails(item, single) {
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
  // What the instrument itself reports about this command: the driver's text, shown as such.
  const said = Array.isArray(item.instrument_notes) ? item.instrument_notes.map(String) : [];
  const earliest = Number(item.earliest_start_s) || 0;
  const latest = Number(item.latest_start_s) || 0;
  const when = [];
  if (earliest > 0) when.push("starts no earlier than " + duration(earliest) + " after your approval");
  if (latest > earliest) when.push("the waits before it can take up to " + duration(latest));
  const summary = item.summary ? h("p", { class: "summary muted" }, shown(item.summary)) : null;
  return h(
    "div",
    { class: "step-extra" },
    single ? summary : null,
    when.length ? h("p", { class: "item-when" }, icon("hourglass"), "When: " + when.join("; ") + ".") : null,
    said.length
      ? h(
          "div",
          { class: "instrument-says" },
          h("p", { class: "requester-label", text: "The instrument says (the driver's words, not labmux's):" }),
          h("ul", {}, said.map((text) => h("li", {}, shown(text)))),
        )
      : null,
    reasons.length ? h("ul", { class: "reasons step-why", "aria-label": "Why this step needs the approval" }, reasons.map((reason) => h("li", {}, shown(reason)))) : null,
    h(
      "details",
      { class: "step-params" },
      h("summary", {}, params.length ? "Parameters: units and allowed ranges" : "Parameters"),
      single ? null : summary,
      table,
    ),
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

// The line beside Deny and Approve.  Its box is as tall as the longest thing it can say (a hidden
// copy of that text shares its grid cell), so that what it says never changes the card's height.
// It must not: a card that changes height moves its own Approve button and the cards around it
// (the tray keeps its bottom edge, the conversation keeps to its end), a moved button rests
// again, and resting changes what this line says - round and round, Approve never available.
function whyLine(why) {
  const longest = Object.values(WHY).reduce((a, b) => (b.length > a.length ? b : a));
  return h("div", { class: "approve-why-box" }, why, h("p", { class: "approve-why approve-why-sizer", "aria-hidden": "true" }, longest));
}

function updateApprove(card) {
  if (card.resolved) return;
  if (card.broken) {
    card.blocked = WHY.broken;
    card.deny.setAttribute("aria-disabled", card.busy ? "true" : "false");
    card.why.textContent = card.busy ? WHY.sending : card.blocked;
    return;
  }
  const missing = card.checks.filter((check) => !check.input.checked).length;
  const wait = card.readyAt - performance.now();
  const settle = card.movedAt + APPROVE_SETTLE_MS - performance.now();
  let why = "";
  if (card.busy) why = WHY.sending;
  else if (missing) why = "Approve is available once every check is ticked (" + missing + " left).";
  else if (wait > 0) {
    why = WHY.highRisk;
    clearTimeout(card.waitTimer);
    card.waitTimer = setTimeout(() => updateApprove(card), wait + 30);
  } else if (settle > 0) {
    why = WHY.moved;
    clearTimeout(card.waitTimer);
    card.waitTimer = setTimeout(() => updateApprove(card), settle + 30);
  }
  card.blocked = why;
  card.approve.setAttribute("aria-disabled", why ? "true" : "false");
  card.deny.setAttribute("aria-disabled", card.busy ? "true" : "false");
  card.why.textContent = why || WHY.ready;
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
  const at = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
  const by = body.approver ? visible(" by " + body.approver + (body.channel ? " via " + body.channel : "")) + " at " + at : "";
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
  card.outcomeText = text;
  card.outcomeClass = "outcome-" + outcome.replace(/[^a-z_]/g, "-");
  // The card folds to one line; what had the focus in it hands it to that line.
  const hadFocus = card.el.contains(document.activeElement);
  card.el.classList.add("resolved", card.outcomeClass);
  card.outcome.hidden = false;
  put(card.outcome, icon(outcome === "approved" ? "check" : "cross"), text);
  card.timer.textContent = "";
  card.why.textContent = "";
  for (const el of card.el.querySelectorAll("button, input, textarea")) {
    el.setAttribute("aria-disabled", "true");
    if (el.tagName !== "BUTTON") el.disabled = true;
  }
  if (hadFocus) card.outcome.focus({ preventScroll: true });
  announce("Request " + describeRequest(card.req) + ": " + text);
  updateTitle();
  refreshToolWaits();
  setTimeout(() => removeCard(card), RESOLVED_CARD_MS);
}

// A decided card leaves the tray; in the conversation it stays as one line of the record.
function removeCard(card) {
  const hadFocus = card.el.contains(document.activeElement);
  const home = card.el.parentNode;
  let line = null;
  if (home && home !== $("approval-cards") && home.isConnected) {
    line = h(
      "p",
      { class: "card-decided " + (card.outcomeClass || ""), tabindex: "-1" },
      h("span", { class: "corner", "aria-hidden": "true" }, "\u23bf"),
      h("span", { class: "card-decided-text" }, card.outcomeText || "Decided."),
    );
    card.el.replaceWith(line);
  } else {
    card.el.remove();
  }
  state.cards.delete(card.id);
  updateTitle();
  updateTray();
  if (hadFocus) {
    const next = pendingCards()[0];
    if (next) next.deny.focus();
    else if (line) line.focus();
    else focusApprovals();
  }
}

// Where each waiting card belongs: under the tool call of the conversation in view that is
// waiting for it, or in the tray above the message box (requests of another chat, an MCP
// client, the command line, or one this page cannot place).  A card that moves rests its
// Approve button again (notePlace), like any card that moves on the screen.
function placeCards() {
  const tray = $("approval-cards");
  const homes = new Map();
  for (const tool of state.chat.tools.values()) {
    if (tool.waitFor && !homes.has(tool.waitFor) && tool.cardSlot && tool.cardSlot.isConnected) homes.set(tool.waitFor, tool.cardSlot);
  }
  for (const card of state.cards.values()) {
    if (card.resolved) continue; // a decided card stays where it was decided
    const home = homes.get(card.id) || tray;
    if (card.el.parentNode !== home) {
      const active = card.el.contains(document.activeElement) ? document.activeElement : null;
      home.append(card.el);
      if (active) active.focus({ preventScroll: true });
      if (home !== tray) toLatest();
      notePlace(card);
    }
  }
  updateTray();
}

// The cards of a transcript that is about to be emptied go back to the tray, so that a waiting
// request is never taken off the page with the conversation it came from.
function rescueCards() {
  const tray = $("approval-cards");
  for (const card of state.cards.values()) {
    if (!card.resolved && card.el.parentNode !== tray) {
      tray.append(card.el);
      notePlace(card);
    }
  }
  for (const tool of state.chat.tools.values()) tool.waitFor = null;
  updateTray();
}

function updateTray() {
  const cards = $("approval-cards");
  $("approvals").hidden = cards.childElementCount === 0 && !state.approvalsProblem;
}

function focusCard(card) {
  closeDrawers();
  card.el.scrollIntoView({ block: "start", behavior: prefersReducedMotion() ? "auto" : "smooth" });
  card.deny.focus({ preventScroll: true });
}

function focusFirstCard() {
  const first = pendingCards()[0];
  if (first) focusCard(first);
}

function focusApprovals() {
  const first = pendingCards()[0];
  if (first) focusCard(first);
  else if (!$("approvals").hidden) $("approvals").focus();
  else $("approvals-empty").focus();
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
  row.name = h("h4", { class: "device-name" });
  row.state = h("span", { class: "state" });
  row.tag = h("span", { class: "tag" });
  row.caps = h("p", { class: "caps" });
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
    h(
      "div",
      { class: "device-row" },
      h("div", { class: "device-main" }, row.name, h("p", { class: "device-meta" }, row.state, row.tag), row.caps),
      h("div", { class: "device-actions" }, row.toggle, row.stop),
    ),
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
  row.caps.title = row.caps.textContent;
  row.caps.hidden = !row.caps.textContent;
  row.stop.setAttribute("aria-label", "Stop " + name);
  row.toggle.setAttribute("aria-label", "Details of " + name);
}

function renderDeviceState(row, id) {
  const info = state.deviceStates[id] || {};
  const word = String(info.state || "unknown");
  const label = STATE_WORDS[word] || word;
  row.state.className = "state state-" + word.replace(/[^a-z_]/g, "");
  put(
    row.state,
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
    h("h5", { text: "Properties (refreshed every 2 s while open)" }),
    props.length
      ? h("table", { class: "props" }, h("thead", {}, h("tr", {}, ["Property", "Value", "Unit"].map((t) => h("th", { scope: "col", text: t })))), row.values)
      : h("p", { class: "muted", text: "This device has no properties." }),
    row.readNote,
    h("h5", { text: "Commands it offers (for reference; this page does not send commands)" }),
    commandItems.length ? h("ul", { class: "commands" }, commandItems) : h("p", { class: "muted", text: "No commands." }),
    h("h5", { text: "About this device" }),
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
  // The Activity tab says how many jobs are under way, so that they are not out of mind behind it.
  put($("tab-activity"), "Activity", active.length ? h("span", { class: "tab-count" }, String(active.length)) : null);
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
  renderStarters();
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
      { class: "automation-meta" },
      steps + (steps === 1 ? " step" : " steps"),
      devices.length ? h("span", {}, " \u00b7 devices: ", longText(devices.join(", "))) : null,
      item.saved_at ? h("span", {}, " \u00b7 saved " + savedWhen(item.saved_at)) : null,
      item.saved_by ? h("span", {}, " by ", longText(String(item.saved_by))) : null,
    ),
    confirming
      ? h(
          "div",
          { class: "automation-actions confirming", role: "group", "aria-label": "Confirm deleting " + name },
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
    closeDrawers();
  } else {
    automationStatus("\u201c" + name + "\u201d was not sent: " + state.chat.error.textContent, true);
  }
}

async function modifyAutomation(name) {
  let handback;
  try {
    handback = await fetchHandback(name);
  } catch (error) {
    automationStatus("\u201c" + name + "\u201d could not be loaded: " + problemText(error), true);
    return;
  }
  setAttachment(handback);
  closeDrawers();
  fillComposer('Change the saved automation "' + name + '": ');
  automationStatus("The steps of \u201c" + name + "\u201d are attached to your next chat message. Say what to change and send it.");
}

// A starter of the empty conversation: the saved steps attached, and the sentence that "Run again"
// sends, in the message box - nothing is sent until the person sends it.
async function attachToRun(name) {
  let handback;
  try {
    handback = await fetchHandback(name);
  } catch (error) {
    automationStatus("\u201c" + name + "\u201d could not be loaded: " + problemText(error), true);
    return;
  }
  setAttachment(handback);
  fillComposer('Run the saved automation "' + name + '" again: validate it with a dry run, show me the plan, then run it.');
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
      h("span", {}, "attached: ", longText(attachment.name), ", " + stepsWords(attachment.steps)),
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
    "Save as an automation",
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
//
// The conversation is the middle of the page: the person's messages as bubbles on the right, the
// model's answers as prose (its Markdown drawn by markdown.js), and what the model does as one
// line per tool call - a bullet for its state, the tool's name, a short summary of its arguments,
// and under it one line that summarises the result; the details are one click away.

function renderChatFrame() {
  const box = $("chat-body");
  const chat = state.session.chat || {};
  const c = state.chat;
  // A fresh frame (after signing in again) has an empty transcript: open the chat anew.
  closeChatStream();
  c.current = null;
  c.tools.clear();
  $("new-chat").hidden = !chat.available;
  $("chats").hidden = !chat.available;
  $("composer-help").hidden = !chat.available;
  put($("composer-slot"));
  if (!chat.available) {
    c.transcript = null;
    c.thread = null;
    c.input = null;
    c.listEl = null;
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
  c.listEl = $("chat-list");
  c.thread = h("div", { class: "thread" });
  c.transcript = h("div", { class: "transcript", role: "log", "aria-label": "Conversation with the model", "aria-live": "off", tabindex: "0" }, c.thread);
  c.jump = h("button", { class: "jump-latest", type: "button", hidden: true, on: { click: () => toLatest(true) } }, icon("arrow-down"), "Jump to the latest");
  c.statusEl = h("p", { class: "chat-status", role: "status" });
  c.input = h("textarea", {
    id: "composer-input",
    rows: "1",
    placeholder: "Describe what the bench should do",
    "aria-describedby": "composer-help",
    maxlength: String((state.session.console && state.session.console.max_message_chars) || 8000),
  });
  c.send = h("button", { class: "round-btn send-btn", type: "submit", "aria-label": "Send", title: "Send (Enter)" }, icon("arrow-up"));
  c.stop = h("button", { class: "round-btn btn-stop-turn", type: "button", hidden: true, "aria-label": "Stop the model", title: "Stop the model", on: { click: stopTurn } }, icon("square"));
  c.error = h("p", { class: "form-error", role: "alert" });
  c.attachmentEl = h("div", { class: "composer-attachment", hidden: true });
  c.attachment = null;
  c.stick = true;
  const form = h(
    "form",
    { class: "composer", novalidate: true },
    c.statusEl,
    h("label", { for: "composer-input", class: "sr-only", text: "Message to the model" }),
    h("div", { class: "composer-box" }, c.attachmentEl, c.input, h("div", { class: "composer-row" }, c.error, c.send, c.stop)),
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
  c.input.addEventListener("input", autogrow);
  // Unpinned only when the person scrolls up: the scroll events of this page's own scrolling, and
  // the content growing under them, leave it pinned.
  c.lastTop = 0;
  c.transcript.addEventListener(
    "scroll",
    () => {
      const top = c.transcript.scrollTop;
      if (nearBottom(c.transcript)) c.stick = true;
      else if (top < c.lastTop - 2) c.stick = false;
      c.lastTop = top;
      c.jump.hidden = c.stick;
    },
    { passive: true },
  );
  if (state.watcher) state.watcher.observe(c.thread);
  put(box, c.transcript, c.jump);
  put($("composer-slot"), form);
  renderChatList();
  renderTranscriptEmpty();
}

// The message box grows with what is typed, up to two fifths of the window.
function autogrow() {
  const input = state.chat.input;
  if (!input) return;
  input.style.height = "auto";
  input.style.height = Math.min(input.scrollHeight + 2, Math.round(window.innerHeight * 0.4)) + "px";
  toLatest();
}

function fillComposer(text) {
  const c = state.chat;
  if (!c.input) return;
  c.input.value = text;
  autogrow();
  c.input.focus();
  c.input.setSelectionRange(c.input.value.length, c.input.value.length);
}

// The conversation keeps to its end while the model writes, unless the person has scrolled up.
function toLatest(force = false) {
  const c = state.chat;
  if (!c.transcript) return;
  if (force) c.stick = true;
  if (c.stick) {
    c.transcript.scrollTop = c.transcript.scrollHeight;
    c.lastTop = c.transcript.scrollTop;
  }
  if (c.jump) c.jump.hidden = c.stick;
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
      [...c.list.values()].map((chat, index) => {
        const id = chat.chat_id;
        const title = String(chat.title || "Chat " + (index + 1));
        const current = id === c.current;
        return h(
          "li",
          { class: "chat-item" + (current ? " current" : "") },
          h(
            "button",
            {
              class: "chat-tab",
              type: "button",
              "aria-current": current ? "true" : null,
              "data-focus-key": "chat-" + id,
              on: {
                click: () => {
                  openChat(id);
                  closeDrawers();
                },
              },
            },
            clipText(title),
            chat.busy ? h("span", { class: "busy" }, "working") : null,
          ),
          h(
            "button",
            {
              class: "icon-btn chat-close",
              type: "button",
              title: "Close this chat",
              "aria-label": "Close this chat: " + title,
              "data-focus-key": "close-" + id,
              on: { click: () => closeChat(id) },
            },
            icon("cross"),
          ),
        );
      }),
    ),
  );
  const current = c.current ? c.list.get(c.current) : null;
  setBusy(!!(current && current.busy));
}

function setBusy(busy) {
  const c = state.chat;
  if (!c.stop) return;
  c.stop.hidden = !busy;
  c.send.hidden = busy;
  c.send.setAttribute("aria-disabled", busy ? "true" : "false");
  c.statusEl.textContent = busy ? "The model is working. Stop the model ends its turn; jobs it started keep running." : "";
}

// What a person can ask this bench, as starters for the message box (they fill it; they do not send).
function starterRequests() {
  const caps = new Set(state.labDevices.flatMap((device) => (Array.isArray(device.capabilities) ? device.capabilities.map(String) : [])));
  const out = [{ text: "What is on the bench?" }];
  if (caps.has("liquid_handling") && caps.has("absorbance_reading")) {
    out.push({ text: "Make a two-fold dilution series in row A and read it at 450 nm" });
  }
  if (caps.has("temperature_sensing")) out.push({ text: "Read the temperature of every instrument that measures one" });
  else if (state.labDevices.length) out.push({ text: "Read the current values of every instrument" });
  const saved = (state.automations.list || []).find((item) => item && item.name && !item.error);
  if (saved && state.automations.available && !chatBlockedReason()) {
    out.push({ label: "Run a saved automation: " + String(saved.name), automation: String(saved.name) });
  }
  return out.slice(0, 4);
}

function renderStarters() {
  const c = state.chat;
  if (!c.startersEl || !c.startersEl.isConnected) return;
  keepFocus(c.startersEl, () =>
    put(
      c.startersEl,
      starterRequests().map((starter, index) =>
        h(
          "button",
          {
            class: "starter",
            type: "button",
            "data-focus-key": "starter-" + index,
            on: { click: () => (starter.automation ? attachToRun(starter.automation) : fillComposer(starter.text)) },
          },
          longText(starter.label || starter.text),
        ),
      ),
    ),
  );
}

function renderTranscriptEmpty(text) {
  const c = state.chat;
  if (!c.thread) return;
  rescueCards();
  put(c.thread, greeting(text));
  c.tools.clear();
  c.bubble = null;
  c.thinking = null;
  c.nextIndex = 0;
  toLatest(true);
}

function greeting(text) {
  const c = state.chat;
  c.startersEl = h("div", { class: "starters", role: "group", "aria-label": "Starters for the message box" });
  c.greetingEl = h(
    "div",
    { class: "greeting" },
    text ? h("p", { class: "greeting-note", text }) : null,
    h("p", { class: "greeting-title", text: "What should the bench do?" }),
    h("p", {
      class: "greeting-sub",
      text: "Describe what you do by hand. The model looks at the instruments, writes a plan and checks it with a dry run; every request that needs your decision appears here and waits for you.",
    }),
    c.startersEl,
  );
  queueMicrotask(renderStarters);
  return c.greetingEl;
}

async function newChat(focus) {
  const c = state.chat;
  try {
    const { data } = await api("POST", "/api/chats", {});
    c.list.set(data.chat_id, data);
    openChat(data.chat_id);
    closeDrawers();
    if (focus) c.input.focus();
    return data.chat_id;
  } catch (error) {
    c.error.textContent = "No new chat: " + problemText(error);
    return null;
  }
}

async function closeChat(id) {
  const c = state.chat;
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
  rescueCards();
  put(c.thread, greeting());
  c.tools.clear();
  c.bubble = null;
  c.thinking = null;
  c.nextIndex = 0;
  toLatest(true);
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
  if (!c.thread) return;
  const box = c.thread;
  if (typeof entry.index === "number") {
    if (entry.index < c.nextIndex) return; // already shown (a reconnect replays from where it was)
    c.nextIndex = entry.index + 1;
  }
  if (type !== "hello" && c.greetingEl) {
    c.greetingEl.remove();
    c.greetingEl = null;
  }
  switch (type) {
    case "hello":
      if (entry.chat) chatSummary(entry.chat);
      break;
    case "truncated":
      c.nextIndex = Math.max(c.nextIndex, Number(entry.first_index) || 0);
      box.append(note("info", (entry.dropped || "Some") + " earlier entries are no longer kept; a conversation keeps its latest 5000."));
      break;
    case "user_message":
      endBubble();
      box.append(
        h(
          "div",
          { class: "msg msg-user" },
          h("p", { class: "msg-who" }, longText(entry.operator || "operator"), entry.ts ? h("span", { text: " \u00b7 " + clock(entry.ts) }) : null),
          h("div", { class: "msg-body" }, userText(String(entry.text || ""))),
        ),
      );
      break;
    case "text_delta":
      modelText(String(entry.text || ""));
      break;
    case "thinking_delta":
      if (!c.thinking) {
        c.thinkingText = h("div", { class: "pre" });
        c.thinking = h("details", { class: "thinking" }, h("summary", {}, "Thinking"), c.thinkingText);
        box.append(c.thinking);
      }
      c.thinkingText.append(String(entry.text || ""));
      break;
    case "reply_discarded":
      if (c.bubble) c.bubble.el.classList.add("discarded");
      endBubble();
      box.append(note("warning", "The model's reply above was withdrawn: " + valueText(entry.reason) + "."));
      break;
    case "tool_started":
      endBubble();
      toolStarted(entry);
      break;
    case "tool_finished":
      toolFinished(entry);
      break;
    case "notice":
      box.append(note(entry.level, valueText(entry.text)));
      if (entry.level === "error") announce("Error in the chat: " + entry.text, true);
      break;
    case "turn_finished":
      endBubble();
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
  toLatest();
}

// The model's words, drawn from Markdown as they arrive (a few times a second, not per word).
function modelText(text) {
  const c = state.chat;
  if (!c.bubble) {
    const current = c.list.get(c.current);
    const bubble = { raw: "", timer: null };
    bubble.textEl = h("div", { class: "msg-text md" });
    bubble.el = h(
      "div",
      { class: "msg msg-model" },
      h("p", { class: "msg-who" }, "Model", current && current.model ? h("span", {}, " \u00b7 ", longText(current.model)) : null),
      bubble.textEl,
    );
    c.thread.append(bubble.el);
    c.bubble = bubble;
  }
  const bubble = c.bubble;
  bubble.raw += text;
  if (!bubble.timer) {
    bubble.timer = setTimeout(() => {
      bubble.timer = null;
      drawBubble(bubble);
    }, 40);
  }
}

function drawBubble(bubble) {
  clearTimeout(bubble.timer);
  bubble.timer = null;
  put(bubble.textEl, renderMarkdown(bubble.raw));
  toLatest();
}

function endBubble() {
  const c = state.chat;
  if (c.bubble) drawBubble(c.bubble);
  c.bubble = null;
  c.thinking = null;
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

// -- tool calls ------------------------------------------------------------------------------

function clipped(text, size = 48) {
  const value = String(text);
  return value.length > size ? value.slice(0, size - 1) + "\u2026" : value;
}

/** A short summary of a call's arguments, for its line (the full arguments are one click away). */
function toolArgs(name, args) {
  if (!args || typeof args !== "object") return "";
  const params = (object) =>
    object && typeof object === "object" && !Array.isArray(object)
      ? Object.entries(object).map(([key, value]) => key + "=" + clipped(valueText(value), 32))
      : [];
  switch (name) {
    case "execute_command":
      return [String(args.device_id || "?") + "." + String(args.command || "?"), ...params(args.params)].join(", ");
    case "run_protocol": {
      const parts = [args.name ? "\u201c" + clipped(args.name, 60) + "\u201d" : "unnamed"];
      if (Array.isArray(args.steps)) parts.push(args.steps.length + (args.steps.length === 1 ? " step" : " steps"));
      if (args.dry_run) parts.push("dry run");
      return parts.join(", ");
    }
    case "get_job":
    case "cancel_job":
      return [String(args.job_id || "?"), typeof args.wait_s === "number" ? "wait " + args.wait_s + " s" : null].filter(Boolean).join(", ");
    case "read_properties":
      return [String(args.device_id || "?"), ...(Array.isArray(args.properties) ? args.properties.map(String) : [])].join(", ");
    case "wait":
      return typeof args.seconds === "number" ? args.seconds + " s" : typeof args.wait_s === "number" ? args.wait_s + " s" : compactArgs(args);
    case "emergency_stop":
      return args.reason ? "\u201c" + clipped(args.reason, 60) + "\u201d" : "";
    default:
      if (args.device_id && args.command) return args.device_id + "." + args.command;
      if (args.device_id) return String(args.device_id);
      return compactArgs(args);
  }
}

function compactArgs(args) {
  const keys = Object.keys(args);
  if (!keys.length) return "";
  return clipped(keys.map((key) => key + "=" + valueText(args[key])).join(", "), 90);
}

function jobSummary(job) {
  const parts = [statusWords(job.status)];
  if (typeof job.progress === "number") parts.push(Math.round(Math.max(0, Math.min(1, job.progress)) * 100) + " %");
  if (job.message) parts.push(String(job.message));
  else if (job.error) parts.push(errorText(job.error));
  return parts.join(" - ");
}

/** One line that says what a call came back with. */
function resultSummary(name, data) {
  if (!data || typeof data !== "object") return valueText(data);
  if (name === "list_devices" && Array.isArray(data.devices)) {
    return data.devices.length + (data.devices.length === 1 ? " device" : " devices") + (data.lab ? " on " + data.lab : "");
  }
  if (name === "describe_device" && (data.id || data.name)) {
    const counts = [];
    const size = (value) => (Array.isArray(value) ? value.length : value && typeof value === "object" ? Object.keys(value).length : 0);
    if (size(data.commands)) counts.push(size(data.commands) + " commands");
    if (size(data.properties)) counts.push(size(data.properties) + " properties");
    return [String(data.name || data.id), [data.vendor, data.model].filter(Boolean).join(" "), counts.join(", ")].filter(Boolean).join(" - ");
  }
  if (name === "read_properties" && data.properties && typeof data.properties === "object") {
    const entries = Object.entries(data.properties);
    const shownValues = entries.slice(0, 3).map(([key, reading]) => {
      if (reading && reading.error) return key + " could not be read";
      const value = reading && typeof reading === "object" && "value" in reading ? reading.value : reading;
      const unit = reading && reading.unit ? " " + unitText(reading.unit) : "";
      return key + " " + clipped(valueText(value), 24) + unit;
    });
    return shownValues.join(", ") + (entries.length > 3 ? ", \u2026 (" + entries.length + " properties)" : "");
  }
  if (name === "run_protocol" && typeof data.valid === "boolean" && !data.job_id) {
    const steps = Array.isArray(data.steps) ? data.steps : [];
    if (data.valid) {
      const asked = steps.filter((step) => step && step.needs_approval).length;
      return "valid - " + steps.length + (steps.length === 1 ? " step" : " steps") + ", " + asked + " need approval - nothing ran (dry run)";
    }
    const refused = steps.find((step) => step && (step.error || step.problem));
    return "refused by the dry run" + (refused ? " - " + errorText(refused.error || refused.problem) : data.error ? " - " + errorText(data.error) : "");
  }
  if (data.job_id) return jobSummary(data);
  if (name === "get_lab_status") {
    const devices = data.devices && typeof data.devices === "object" ? Object.keys(data.devices).length : 0;
    const parts = [devices + " devices"];
    if (typeof data.active_job_count === "number") parts.push(data.active_job_count + " active jobs");
    if (typeof data.pending_approval_count === "number") parts.push(data.pending_approval_count + " waiting for approval");
    if (data.emergency_stop && data.emergency_stop.engaged) parts.push("EMERGENCY STOP ENGAGED");
    return parts.join(", ");
  }
  if (name === "wait" && typeof data.waited_s === "number") return "waited " + duration(data.waited_s);
  if (name === "stop_device" && data.outcome) {
    return String(data.device_id || "") + " " + (data.outcome === "stopped" ? "accepted the stop" : data.outcome === "not_connected" ? "is not connected - not stopped" : "DID NOT CONFIRM STOPPING");
  }
  if (name === "emergency_stop" && data.emergency_stop) return data.emergency_stop.engaged ? "emergency stop engaged" : "emergency stop not engaged";
  return clipped(compactJson(data), 110);
}

function toolStarted(entry) {
  const c = state.chat;
  const args = entry.arguments && typeof entry.arguments === "object" ? entry.arguments : {};
  const name = String(entry.name || "tool");
  // A call that was never run arrives without its arguments: its line shows the name alone rather
  // than "?" for every value it did not get.
  const call = entry.arguments ? toolArgs(name, args) : "";
  const tool = { entry, args, finished: null, jobId: null, waitFor: null };
  tool.state = h("span", { class: "tool-state running" }, "running\u2026");
  tool.sumText = h("span", { class: "tool-sum-text" });
  tool.sum = h("span", { class: "tool-sum", hidden: true }, h("span", { class: "corner", "aria-hidden": "true" }, "\u23bf"), tool.sumText);
  tool.result = h("div", { class: "tool-result" });
  tool.el = h(
    "details",
    { class: "tool state-running" },
    h(
      "summary",
      {},
      h(
        "span",
        { class: "tool-line" },
        h("span", { class: "tool-bullet", "aria-hidden": "true" }, "\u25cf"),
        h(
          "span",
          { class: "tool-call", title: name + (call ? "(" + call + ")" : "") },
          h("span", { class: "tool-name" }, name),
          call ? h("span", { class: "tool-args" }, "(" + call + ")") : null,
        ),
        tool.state,
      ),
      tool.sum,
    ),
    h("div", { class: "tool-detail" }, h("p", { class: "label", text: "Arguments" }), h("pre", {}, longText(prettyJson(args))), tool.result),
  );
  tool.wait = h("p", { class: "tool-sub tool-wait", hidden: true });
  tool.cardSlot = h("div", { class: "tool-cardslot" });
  tool.job = h("div", { class: "tool-sub tool-job", hidden: true });
  tool.box = h("div", { class: "tool-box" }, tool.el, tool.wait, tool.cardSlot, tool.job);
  c.tools.set(entry.call_id, tool);
  c.thread.append(tool.box);
  refreshToolWaits();
  return tool;
}

function setToolState(tool, kind, word) {
  tool.el.className = "tool state-" + kind;
  tool.state.className = "tool-state " + kind;
  tool.state.textContent = word;
}

function toolFinished(entry) {
  const c = state.chat;
  let tool = c.tools.get(entry.call_id);
  if (!tool) tool = toolStarted({ call_id: entry.call_id, name: entry.name, arguments: null });
  tool.finished = entry;
  const name = String(tool.entry.name || entry.name || "");
  const data = entry.data && typeof entry.data === "object" ? entry.data : { value: entry.data };
  const error = data.error && typeof data.error === "object" ? data.error : null;
  const code = error ? String(error.code || "") : "";
  const parts = [];
  let summary;
  const agentOwn = error && !own(data, "job_id") && (NOT_RUN_CODES.has(code) || NO_RESULT_CODES.has(code));
  if (agentOwn) {
    const label = NOT_RUN_CODES.has(code) ? "not run" : "no result";
    setToolState(tool, "notrun", label);
    parts.push(h("p", { class: "muted" }, label[0].toUpperCase() + label.slice(1) + " (" + code + "): ", longText(errorText(error))));
    const said = errorText(error);
    // The lab's own message often begins with the same words ("Not run: ..."): say them once.
    summary = said.toLowerCase().startsWith(label + ":") ? said : label + ": " + said;
  } else if (error && code === "stopped" && data.status === "cancelled") {
    // Ended by its stop (a stop command, the instrument's stop key): nothing went wrong.
    setToolState(tool, "stopped", "stopped");
    parts.push(h("p", {}, h("strong", { text: "Stopped: " }), longText(errorText(error))));
    summary = "stopped - " + errorText(error);
  } else if (entry.is_error || error) {
    setToolState(tool, "error", "error");
    parts.push(h("p", { class: "bad" }, h("strong", { text: "Error" + (code ? " (" + code + ")" : "") + ": " }), longText(errorText(error) || "the tool reported an error")));
    if (error && error.hint) parts.push(h("p", { class: "hint" }, "Hint: ", longText(String(error.hint))));
    summary = (code ? code + ": " : "") + (errorText(error) || "the tool reported an error");
  } else {
    setToolState(tool, "ok", "ok");
    summary = resultSummary(name, data);
  }
  if (data.replayed === true) parts.push(h("p", { class: "muted", text: REPLAYED_TEXT }));
  if (data.duplicate_of_pending === true) parts.push(h("p", { class: "muted", text: DUPLICATE_TEXT }));
  const deviceStop = error && error.details && error.details.device_stop;
  if (deviceStop) parts.push(h("div", { class: "unsafe-box", role: "alert" }, h("strong", { text: "Device stop: " }), h("pre", {}, longText(prettyJson(deviceStop)))));
  const unsafe = unsafeTexts(data);
  for (const text of unsafe) parts.push(h("p", { class: "unsafe-box", role: "alert" }, icon("warning"), longText(text)));
  parts.push(h("p", { class: "label", text: "What the lab answered" }), h("pre", {}, longText(prettyJson(entry.data))));
  put(tool.result, parts);
  tool.jobId = data.job_id || (error && error.details && error.details.job_id) || null;
  // The call that started a job keeps the job's live line (progress, and Save for a protocol) as
  // its result line; any other call (get_job, ...) says in one line what it came back with.
  tool.ownsJob = !!(tool.jobId && JOB_TOOLS.has(name));
  tool.sumText.textContent = summary || "done";
  tool.sum.hidden = tool.ownsJob && tool.el.classList.contains("state-ok");
  if (deviceStop || unsafe.length) tool.el.open = true;
  refreshToolJobs(tool.jobId);
  refreshToolWaits();
}

const JOB_TOOLS = new Set(["execute_command", "run_protocol"]);

function refreshToolJobs(jobId) {
  if (!jobId) return;
  for (const tool of state.chat.tools.values()) {
    if (tool.jobId !== jobId || !tool.ownsJob) continue;
    const job = state.jobs.get(jobId) || (tool.finished && tool.finished.data) || {};
    const fraction = typeof job.progress === "number" ? Math.max(0, Math.min(1, job.progress)) : null;
    const active = isActive(job);
    const words = [statusWords(job.status)];
    if (fraction !== null) words.push(Math.round(fraction * 100) + " %");
    if (job.message) words.push(String(job.message));
    keepFocus(tool.job, () =>
      put(
        tool.job,
        h("span", { class: "corner", "aria-hidden": "true" }, "\u23bf"),
        h(
          "span",
          { class: "tool-job-line" },
          h("span", {}, "Job ", h("code", {}, longText(jobId)), ": ", h("strong", {}, longText(words.join(" - ")))),
          fraction !== null && active ? h("progress", { class: "tool-progress", max: "1", value: String(fraction), "aria-label": "Progress of " + jobId }) : null,
          tool.entry && tool.entry.name === "run_protocol" ? saveButton({ kind: "protocol", ...job, job_id: jobId }) : null,
        ),
      ),
    );
    tool.job.hidden = false;
  }
  refreshToolWaits();
  toLatest();
}

function findCard(tool, claimed) {
  const args = tool.args || {};
  const jobId = tool.jobId;
  for (const card of pendingCards()) {
    if (claimed.has(card.id)) continue;
    const req = card.req;
    if (jobId && req.job_id === jobId) return card;
    if (req.source !== "web-chat" || tool.finished) continue;
    const items = Array.isArray(req.items) ? req.items : [];
    if (req.kind === "protocol" && args.name && req.title === args.name) return card;
    if (req.kind !== "protocol" && items.some((item) => item.device_id === args.device_id && item.command === args.command)) return card;
  }
  return null;
}

// Which tool call of the conversation in view is waiting for which card: its bullet turns amber,
// its result line says so and leads to the card, and the card is placed under it.
function refreshToolWaits() {
  const claimed = new Set();
  for (const tool of state.chat.tools.values()) {
    const job = tool.jobId ? state.jobs.get(tool.jobId) : null;
    const waiting = job ? job.status === "pending_approval" : !tool.finished;
    const card = waiting ? findCard(tool, claimed) : null;
    if (card) claimed.add(card.id);
    if (!card) {
      tool.wait.hidden = true;
      tool.waitFor = null;
      if (!tool.finished) setToolState(tool, "running", "running\u2026");
      continue;
    }
    if (!tool.finished) setToolState(tool, "waiting", "waiting for your decision");
    if (tool.waitFor === card.id && !tool.wait.hidden) continue;
    tool.waitFor = card.id;
    tool.wait.hidden = false;
    put(
      tool.wait,
      h("span", { class: "corner", "aria-hidden": "true" }, "\u23bf"),
      h(
        "button",
        {
          class: "btn-wait",
          type: "button",
          on: {
            click: () => {
              const target = state.cards.get(card.id);
              if (target && !target.resolved) focusCard(target);
            },
          },
        },
        "Waiting for your approval below - show the request",
      ),
    );
  }
  placeCards();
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
  if (text) c.thread.append(note(stop === "error" ? "error" : "warning", text));
  c.thread.append(h("p", { class: "turn-end", text: "End of the model's turn" + (entry.model ? " (" + entry.model + ")" : "") }));
  const current = c.list.get(c.current);
  if (current) current.busy = false;
  c.turnsEnded = (c.turnsEnded || 0) + 1;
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
    autogrow();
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
  // A quick turn can end (its turn_finished arrives on the stream) before this request's answer
  // does; marking the chat busy after that would leave "working" and "Stop the model" up for a
  // turn that is over.
  const endedBefore = c.turnsEnded || 0;
  try {
    await api("POST", "/api/chats/" + encodeURIComponent(id) + "/messages", { text });
    if ((c.turnsEnded || 0) === endedBefore) {
      const summary = c.list.get(id);
      if (summary) summary.busy = true;
      setBusy(true);
    }
    renderChatList();
    toLatest(true);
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
