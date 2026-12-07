// Markdown for the model's replies, built as DOM nodes.
//
// A model's reply is untrusted text: it can repeat what a device name, a
// protocol title or a web page told the model.  So this renderer never parses
// markup.  It understands a small, fixed part of Markdown - paragraphs,
// headings, bold, italic, inline and fenced code, ordered and unordered lists,
// tables written with |, block quotes, rules and links - and builds every
// element itself with createElement and text nodes; a "<script>" in a reply
// stays the text "<script>".  A link is made only for an https address
// (without a user name or password in it), opens in a new tab without a
// referrer, and shows its address as its tooltip; anything else that looks
// like a link is shown as the text it is.
//
// Two departures from CommonMark, both so that replies written as plain text
// still read as their author wrote them: a single line break inside a
// paragraph stays a line break, and a paragraph whose lines are aligned in
// columns with runs of spaces (a table typed with spaces) keeps its spacing
// in a monospace block.  List numbers are shown as written ("6. Report."),
// as text, so that what is copied or searched is what was written.
//
// Headings in a reply are drawn as bold lines, not as the page's headings:
// the page's outline belongs to the page.

const MAX_DEPTH = 6;
const MAX_INLINE_DEPTH = 5;
// A line longer than this is shown as plain text.  Finding where emphasis or a link closes takes
// time that grows with the square of a line's length when nothing closes, and a reply is drawn
// again while it streams: a long enough line of unclosed marks would freeze the page - and with
// it the emergency stop button.  A line of 4000 characters takes at most about 40 ms.
const MAX_INLINE_CHARS = 4000;

const FENCE = /^( {0,3})(`{3,}|~{3,})(.*)$/;
const FENCE_CLOSE = /^ {0,3}(`{3,}|~{3,})[ \t]*$/;
const HEADING = /^ {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$/;
const RULE = /^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$/;
const QUOTE = /^ {0,3}> ?(.*)$/;
const ITEM = /^( *)([-*+]|\d{1,9}[.)])(?:[ \t]+(.*))?$/;
const DELIMITER_ROW = /^ {0,3}\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$/;
const ALIGNED = /\S {2,}\S/;
const PUNCTUATION = /[!-/:-@[-`{-~]/;
// Where an underscore may open emphasis: at the start, after a space or an opening bracket or quote.
const UNDERSCORE_BEFORE = /[\s([{"'\u2018\u201c*~-]/;
const AFTER_CLOSER = /[\s!-/:-@[-`{-~\u2019\u201d]/;
const SCHEME = "https:" + "//";
const BARE_URL = /^https:\/\/[^\s<>]*[^\s<>.,;:!?'")\]]/;

/** The reply as a fragment of DOM nodes. */
export function renderMarkdown(source) {
  const fragment = document.createDocumentFragment();
  const lines = String(source)
    .replace(/\r\n?/g, "\n")
    .split("\n")
    .map((line) => line.replace(/^[ \t]+/, (space) => space.replace(/\t/g, "    ")));
  for (const node of blocks(lines, 0)) fragment.append(node);
  return fragment;
}

function make(tag, cls, text) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text !== undefined) el.textContent = text;
  return el;
}

function blank(line) {
  return line.trim() === "";
}

function indentOf(line) {
  return line.length - line.replace(/^ +/, "").length;
}

function isTableStart(lines, i) {
  if (i + 1 >= lines.length || !lines[i].includes("|")) return false;
  const delimiter = lines[i + 1];
  if (!DELIMITER_ROW.test(delimiter) || !delimiter.includes("-")) return false;
  return cells(lines[i]).length === cells(delimiter).length;
}

function startsBlock(lines, i) {
  const line = lines[i];
  return FENCE.test(line) || HEADING.test(line) || RULE.test(line) || QUOTE.test(line) || ITEM.test(line) || isTableStart(lines, i);
}

function blocks(lines, depth) {
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (blank(line)) {
      i += 1;
      continue;
    }
    let m = FENCE.exec(line);
    if (m && !(m[2][0] === "`" && m[3].includes("`"))) {
      const body = [];
      let j = i + 1;
      for (; j < lines.length; j += 1) {
        const close = FENCE_CLOSE.exec(lines[j]);
        if (close && close[1][0] === m[2][0] && close[1].length >= m[2].length) break;
        const own = Math.min(indentOf(lines[j]), m[1].length);
        body.push(lines[j].slice(own));
      }
      out.push(codeBlock(body.join("\n"), m[3].trim().split(/\s+/)[0] || ""));
      i = j + 1;
      continue;
    }
    if ((m = HEADING.exec(line))) {
      const level = m[1].length;
      const el = make("p", "md-heading md-h" + level);
      inline(el, (m[2] || "").trim(), 0);
      out.push(el);
      i += 1;
      continue;
    }
    if (RULE.test(line)) {
      out.push(make("hr", "md-rule"));
      i += 1;
      continue;
    }
    if (QUOTE.test(line)) {
      const inner = [];
      while (i < lines.length && (m = QUOTE.exec(lines[i]))) {
        inner.push(m[1]);
        i += 1;
      }
      const quote = make("blockquote", "md-quote");
      if (depth < MAX_DEPTH) for (const node of blocks(inner, depth + 1)) quote.append(node);
      else quote.append(paragraph(inner));
      out.push(quote);
      continue;
    }
    if (isTableStart(lines, i)) {
      i = table(lines, i, out);
      continue;
    }
    if (ITEM.test(line) && depth < MAX_DEPTH) {
      i = list(lines, i, depth, out);
      continue;
    }
    const para = [line];
    i += 1;
    while (i < lines.length && !blank(lines[i]) && !startsBlock(lines, i)) {
      para.push(lines[i]);
      i += 1;
    }
    out.push(paragraph(para));
  }
  return out;
}

function codeBlock(text, language) {
  const box = make("div", "md-code");
  if (language) box.append(make("p", "md-code-lang", language));
  const pre = make("pre");
  pre.append(make("code", "", text));
  box.append(pre);
  return box;
}

function paragraph(lines) {
  const rows = lines.filter((line) => !blank(line));
  // A table typed with spaces, or an indented block: keep the spacing as it was written.
  if ((rows.length >= 2 && rows.every((line) => ALIGNED.test(line.trim()))) || (rows.length && rows.every((line) => indentOf(line) >= 4))) {
    const cut = Math.min(...rows.map(indentOf));
    return make("pre", "md-pre", lines.map((line) => line.slice(Math.min(cut, indentOf(line))).replace(/\s+$/, "")).join("\n"));
  }
  const p = make("p");
  lines.forEach((line, index) => {
    if (index) p.append(make("br"));
    inline(p, line.trim(), 0);
  });
  return p;
}

function cells(row) {
  let text = row.trim();
  if (text.startsWith("|")) text = text.slice(1);
  if (text.endsWith("|") && !text.endsWith("\\|")) text = text.slice(0, -1);
  const out = [];
  let current = "";
  let ticks = 0;
  for (let k = 0; k < text.length; k += 1) {
    const ch = text[k];
    if (ch === "\\" && text[k + 1] === "|") {
      current += "|";
      k += 1;
    } else if (ch === "`") {
      ticks ^= 1;
      current += ch;
    } else if (ch === "|" && !ticks) {
      out.push(current.trim());
      current = "";
    } else {
      current += ch;
    }
  }
  out.push(current.trim());
  return out;
}

function table(lines, start, out) {
  const head = cells(lines[start]);
  const align = cells(lines[start + 1]).map((spec) =>
    spec.startsWith(":") && spec.endsWith(":") ? "center" : spec.endsWith(":") ? "right" : "",
  );
  const tableEl = make("table", "md-table");
  const thead = make("thead");
  const headRow = make("tr");
  head.forEach((text, k) => {
    const th = make("th", align[k] ? "md-al-" + align[k] : "");
    th.setAttribute("scope", "col");
    inline(th, text, 0);
    headRow.append(th);
  });
  thead.append(headRow);
  tableEl.append(thead);
  const tbody = make("tbody");
  let i = start + 2;
  while (i < lines.length && !blank(lines[i]) && lines[i].includes("|")) {
    const row = cells(lines[i]);
    const tr = make("tr");
    head.forEach((_, k) => {
      const td = make("td", align[k] ? "md-al-" + align[k] : "");
      inline(td, row[k] || "", 0);
      tr.append(td);
    });
    tbody.append(tr);
    i += 1;
  }
  tableEl.append(tbody);
  const wrap = make("div", "md-table-wrap");
  wrap.append(tableEl);
  out.push(wrap);
  return i;
}

function list(lines, start, depth, out) {
  const first = ITEM.exec(lines[start]);
  const indent = first[1].length;
  const ordered = /\d/.test(first[2]);
  const sibling = (line) => {
    const m = ITEM.exec(line);
    return m && m[1].length >= indent && m[1].length <= indent + 1 && /\d/.test(m[2]) === ordered && !RULE.test(line) ? m : null;
  };
  const items = [];
  let loose = false;
  let i = start;
  let m;
  while (i < lines.length && (m = sibling(lines[i]))) {
    const offset = m[1].length + m[2].length + 1;
    const body = [m[3] || ""];
    i += 1;
    while (i < lines.length) {
      if (blank(lines[i])) {
        let j = i;
        while (j < lines.length && blank(lines[j])) j += 1;
        if (j < lines.length && indentOf(lines[j]) > indent) {
          for (; i < j; i += 1) body.push("");
          continue;
        }
        break;
      }
      const own = indentOf(lines[i]);
      if (own <= indent) break;
      body.push(lines[i].slice(Math.min(own, offset)));
      i += 1;
    }
    items.push({ marker: m[2], body });
    let j = i;
    while (j < lines.length && blank(lines[j])) j += 1;
    if (j > i && j < lines.length && sibling(lines[j])) {
      loose = true;
      i = j;
    } else if (j > i) {
      break;
    }
  }
  const listEl = make(ordered ? "ol" : "ul", "md-list" + (loose ? " md-loose" : ""));
  for (const item of items) {
    const li = make("li");
    if (ordered) {
      li.append(make("span", "md-marker", item.marker.replace(")", ".")), " ");
    }
    const parts = blocks(item.body, depth + 1);
    // The first paragraph of an item is its text, not a separate block.
    if (parts.length && parts[0].tagName === "P" && !parts[0].className) {
      li.append(...parts.shift().childNodes);
    }
    li.append(...parts);
    listEl.append(li);
  }
  out.push(listEl);
  return i;
}

// -- inline ----------------------------------------------------------------------------------

function safeHref(raw) {
  let url;
  try {
    url = new URL(String(raw).trim());
  } catch {
    return null;
  }
  if (url.protocol !== "https:" || url.username || url.password) return null;
  return url.href;
}

function link(href, fill) {
  const a = document.createElement("a");
  a.className = "md-link";
  a.setAttribute("href", href);
  a.setAttribute("rel", "noopener noreferrer nofollow");
  a.setAttribute("target", "_blank");
  a.setAttribute("title", href);
  fill(a);
  return a;
}

// The closing bracket of a link's text that opens at `start`, or -1.
function closingBracket(text, start) {
  let level = 0;
  for (let k = start; k < text.length; k += 1) {
    const ch = text[k];
    if (ch === "\\") k += 1;
    else if (ch === "`") {
      const end = text.indexOf("`", k + 1);
      if (end < 0) return -1;
      k = end;
    } else if (ch === "[") level += 1;
    else if (ch === "]") {
      level -= 1;
      if (level === 0) return k;
    }
  }
  return -1;
}

function closingParen(text, start) {
  let level = 0;
  for (let k = start; k < text.length; k += 1) {
    const ch = text[k];
    if (ch === "\\") k += 1;
    else if (ch === "(") level += 1;
    else if (ch === ")") {
      level -= 1;
      if (level === 0) return k;
    } else if (ch === "\n") return -1;
  }
  return -1;
}

// Where the emphasis that opens with `mark` at `start` closes, or -1.
function closer(text, start, mark) {
  const ch = mark[0];
  for (let k = start; k <= text.length - mark.length; k += 1) {
    if (text[k] === "\\") {
      k += 1;
      continue;
    }
    if (text[k] === "`") {
      const end = text.indexOf("`", k + 1);
      if (end < 0) return -1;
      k = end;
      continue;
    }
    if (!text.startsWith(mark, k)) continue;
    let run = 0;
    while (text[k + run] === ch) run += 1;
    const before = text[k - 1];
    const after = text[k + run];
    const fits = mark.length === 1 ? run === 1 : run === 2 || (run === 3 && mark.length === 2);
    if (fits && before !== undefined && !/\s/.test(before) && k > start) {
      if (ch !== "_" || after === undefined || AFTER_CLOSER.test(after)) return run === 3 ? k + 1 : k;
    }
    k += run - 1;
  }
  return -1;
}

function inline(parent, text, depth, inLink = false) {
  if (text.length > MAX_INLINE_CHARS) {
    parent.append(document.createTextNode(text));
    return;
  }
  let buffer = "";
  const flush = () => {
    if (buffer) parent.append(document.createTextNode(buffer));
    buffer = "";
  };
  let i = 0;
  while (i < text.length) {
    const ch = text[i];
    if (ch === "\\" && i + 1 < text.length && PUNCTUATION.test(text[i + 1])) {
      buffer += text[i + 1];
      i += 2;
      continue;
    }
    if (ch === "`") {
      const run = /^`+/.exec(text.slice(i))[0];
      let end = text.indexOf(run, i + run.length);
      while (end >= 0 && (text[end + run.length] === "`" || text[end - 1] === "`")) end = text.indexOf(run, end + run.length);
      if (end >= 0) {
        flush();
        let code = text.slice(i + run.length, end);
        if (code.length > 2 && code.startsWith(" ") && code.endsWith(" ")) code = code.slice(1, -1);
        parent.append(make("code", "md-inline-code", code));
        i = end + run.length;
        continue;
      }
      buffer += run;
      i += run.length;
      continue;
    }
    if (ch === "[" && !inLink && depth < MAX_INLINE_DEPTH) {
      const close = closingBracket(text, i);
      if (close > i && text[close + 1] === "(") {
        const end = closingParen(text, close + 1);
        if (end > close) {
          const target = text.slice(close + 2, end).trim().split(/\s+/)[0] || "";
          const href = safeHref(target.replace(/^<|>$/g, ""));
          if (href) {
            flush();
            parent.append(link(href, (a) => inline(a, text.slice(i + 1, close), depth + 1, true)));
          } else {
            buffer += text.slice(i, end + 1); // not an https address: shown as the text it is
          }
          i = end + 1;
          continue;
        }
      }
    }
    if (ch === "<" && !inLink) {
      const m = /^<(https:\/\/[^\s<>]+)>/.exec(text.slice(i));
      const href = m ? safeHref(m[1]) : null;
      if (href) {
        flush();
        parent.append(link(href, (a) => a.append(m[1])));
        i += m[0].length;
        continue;
      }
    }
    if (ch === "h" && !inLink && text.startsWith(SCHEME, i) && (i === 0 || /[\s(]/.test(text[i - 1]))) {
      const m = BARE_URL.exec(text.slice(i));
      const href = m ? safeHref(m[0]) : null;
      if (href) {
        flush();
        parent.append(link(href, (a) => a.append(m[0])));
        i += m[0].length;
        continue;
      }
    }
    if ((ch === "*" || ch === "_" || ch === "~") && depth < MAX_INLINE_DEPTH) {
      let run = 0;
      while (text[i + run] === ch) run += 1;
      const mark = ch === "~" ? (run === 2 ? "~~" : "") : run >= 2 ? ch + ch : ch;
      const next = text[i + mark.length];
      const before = text[i - 1];
      const opens = mark && next !== undefined && !/\s/.test(next) && (ch !== "_" || before === undefined || UNDERSCORE_BEFORE.test(before));
      if (opens) {
        const end = closer(text, i + mark.length, mark);
        if (end > i + mark.length) {
          flush();
          const tag = ch === "~" ? "del" : mark.length === 2 ? "strong" : "em";
          const el = make(tag);
          inline(el, text.slice(i + mark.length, end), depth + 1, inLink);
          parent.append(el);
          i = end + mark.length;
          continue;
        }
      }
      buffer += text.slice(i, i + Math.max(1, run));
      i += Math.max(1, run);
      continue;
    }
    buffer += ch;
    i += 1;
  }
  flush();
}
