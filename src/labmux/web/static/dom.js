// Safe DOM building for the operator console.
//
// Everything the console shows that comes from the lab - device names, a
// model's words, a protocol's title, an instrument's error message - is
// untrusted text.  This module is the only place that creates elements, and it
// can only make text: strings become Text nodes, attributes are set with
// setAttribute and never name an event handler, a URL or a style.  There is no
// way through it to parse markup.  Text a decision is based on (an approval
// card) additionally goes through visible(), which leaves no character in it
// that rearranges or hides what is shown.

const REFUSED_ATTRIBUTE = /^(on.*|href|src|srcdoc|srcset|style|action|formaction|xlink:href|data)$/i;
const SVG_NS = "http://www.w3.org/2000/svg";

/**
 * Create an element.
 *
 * props: `class`, `text` (textContent), `on` ({event: handler}), `dataset`,
 * `hidden`/`disabled`/... (booleans), and any other attribute except the
 * refused ones.  Children: nodes, strings (as text), arrays, null (skipped).
 */
export function h(tag, props, ...children) {
  const el = document.createElement(tag);
  if (props) {
    for (const [key, value] of Object.entries(props)) {
      if (value === undefined || value === null || value === false) continue;
      if (key === "class") el.className = String(value);
      else if (key === "text") el.textContent = String(value);
      else if (key === "on") for (const [type, fn] of Object.entries(value)) el.addEventListener(type, fn);
      else if (key === "dataset") Object.assign(el.dataset, value);
      else {
        if (REFUSED_ATTRIBUTE.test(key)) throw new Error("refused attribute: " + key);
        el.setAttribute(key, value === true ? "" : String(value));
      }
    }
  }
  add(el, children);
  return el;
}

/** Append children (nodes or text) to an element. */
export function add(el, children) {
  for (const child of [children].flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : String(child));
  }
  return el;
}

/** Replace all children of an element. */
export function put(el, ...children) {
  el.replaceChildren();
  return add(el, children);
}

// Characters that act on the display instead of appearing in it: control and
// format characters (line breaks, right-to-left overrides, zero-width
// characters), separators other than the plain space, unassigned and
// private-use code points, lone surrogates.  The same set labmux's own
// prompts escape (labmux.safety.approval.printable).
const ACTS_ON_DISPLAY = /[\p{C}\p{Zl}\p{Zp}]|(?! )\p{Zs}/gu;

/**
 * Text with every character that would act on the display written as its
 * escape (\u202e), so that what a person reads is what is there.  For
 * everything a decision is based on: a right-to-left override inside a
 * parameter value must not make "021 ta taeh" read "heat at 120".
 */
export function visible(value) {
  return String(value).replace(ACTS_ON_DISPLAY, (ch) => {
    const code = ch.codePointAt(0);
    return code <= 0xffff ? "\\u" + code.toString(16).padStart(4, "0") : "\\U" + code.toString(16).padStart(8, "0");
  });
}

/**
 * A parameter value exactly as it will run, for an approval: JSON, in full, on
 * one line of visible characters.  Text is quoted, so that "120" (text) does
 * not read like 120 (a number), spaces at its ends can be seen, and a line
 * break shows as \n.
 */
export function exactText(value) {
  if (value === null || value === undefined) return "not set";
  let text;
  try {
    text = JSON.stringify(value);
  } catch {
    text = undefined;
  }
  return visible(text === undefined ? String(value) : text);
}

/** Text that may be long and has no spaces to break at (ids, paths): it wraps anywhere. */
export function longText(value, tag = "span", cls = "") {
  return h(tag, { class: ("long " + cls).trim(), text: String(value) });
}

/** Text cut to one line with an ellipsis; the full text is in the tooltip and for screen readers. */
export function clipText(value, cls = "") {
  const text = String(value);
  return h("span", { class: ("clip " + cls).trim(), title: text, text });
}

// Icons are fixed drawings (no data goes into them); they are decorative, so
// every one is hidden from assistive technology and always comes with a word.
const ICONS = {
  check: "M4 12.5l5 5L20 6.5",
  cross: "M6 6l12 12M18 6L6 18",
  warning: "M12 3L2 20h20L12 3zM12 10v4.5M12 17.2v.1",
  stop: "M8 2h8l6 6v8l-6 6H8l-6-6V8z",
  pause: "M8 5v14M16 5v14",
  dot: "M12 8a4 4 0 1 0 0.01 0z",
  hourglass: "M6 3h12M6 21h12M7 3c0 5 10 5 10 9s-10 4-10 9M17 3c0 5-10 5-10 9s10 4 10 9",
  chip: "M7 7h10v10H7zM10 3v4M14 3v4M10 17v4M14 17v4M3 10h4M3 14h4M17 10h4M17 14h4",
  sim: "M4 5h16v11H4zM9 20h6M12 16v4",
  flag: "M5 21V4M5 4h11l-2 4 2 4H5",
  person: "M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM4 21c0-4 4-6 8-6s8 2 8 6",
  sidebar: "M4 5h16v14H4zM9.5 5v14",
  panel: "M4 5h16v14H4zM14.5 5v14",
  plus: "M12 5v14M5 12h14",
  "arrow-up": "M12 19V5M6 11l6-6 6 6",
  "arrow-down": "M12 5v14M6 13l6 6 6-6",
  square: "M7 7h10v10H7z",
};

export function icon(name, cls = "") {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", ("icon icon-" + name + " " + cls).trim());
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  const path = document.createElementNS(SVG_NS, "path");
  path.setAttribute("d", ICONS[name] || ICONS.dot);
  svg.append(path);
  return svg;
}

// -- formatting ------------------------------------------------------------------------------

/** A time of day from epoch seconds or an ISO string; empty when unknown. */
export function clock(value) {
  if (value === null || value === undefined || value === "") return "";
  const date = typeof value === "number" ? new Date(value * 1000) : new Date(String(value));
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
}

/** A short duration: "4 s", "2 min 05 s", "1 h 03 min". */
export function duration(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  if (s < 60) return s + " s";
  if (s < 3600) return Math.floor(s / 60) + " min " + String(s % 60).padStart(2, "0") + " s";
  return Math.floor(s / 3600) + " h " + String(Math.floor((s % 3600) / 60)).padStart(2, "0") + " min";
}

/** A countdown "m:ss". */
export function countdown(seconds) {
  const s = Math.max(0, Math.ceil(Number(seconds) || 0));
  return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");
}

/** A parameter or property value as text. */
export function valueText(value) {
  if (value === null || value === undefined) return "not set";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  return compactJson(value);
}

export function compactJson(value) {
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

export function prettyJson(value) {
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

/** Units as labmux writes them, made easier to read ("degC" -> "\u00b0C"). */
export function unitText(unit) {
  if (unit === null || unit === undefined || unit === "" || unit === "1") return "";
  const text = String(unit);
  const known = { degC: "\u00b0C", degF: "\u00b0F", uL: "\u00b5L", ul: "\u00b5L", um: "\u00b5m", us: "\u00b5s" };
  return Object.prototype.hasOwnProperty.call(known, text) ? known[text] : text;
}

/** The text of the lab's error object (`{code, message, hint}`), or of anything else. */
export function errorText(error) {
  if (!error) return "";
  if (typeof error === "string") return error;
  const parts = [];
  if (error.message) parts.push(String(error.message));
  if (error.code && !parts.length) parts.push(String(error.code));
  return parts.join(" ") || compactJson(error);
}

/** Words for a risk level, so that colour is never the only sign. */
export function riskWords(risk) {
  const r = String(risk || "unknown");
  return { safe: "SAFE", low: "LOW RISK", moderate: "MODERATE RISK", high: "HIGH RISK" }[r] || r.toUpperCase();
}

/** The marker the lab puts in every message about a device that may not be safe. */
export const UNSAFE_MARK = "DID NOT CONFIRM A SAFE STATE";

/** Every string anywhere inside `value` that carries the unsafe marker. */
export function unsafeTexts(value, found = [], depth = 0) {
  if (depth > 12 || value === null || value === undefined) return found;
  if (typeof value === "string") {
    if (value.includes(UNSAFE_MARK) && !found.includes(value)) found.push(value);
  } else if (Array.isArray(value)) {
    for (const item of value) unsafeTexts(item, found, depth + 1);
  } else if (typeof value === "object") {
    for (const item of Object.values(value)) unsafeTexts(item, found, depth + 1);
  }
  return found;
}
