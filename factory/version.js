// The board's own version, in the app bar of every page (factory/boardversion.py):
//  - says when the board runs older code than the remote's main branch, with both commits;
//  - says why it cannot update when the checkout is not a clean copy of main;
//  - "Aktualisieren und neu starten" fast-forwards the checkout and restarts the board;
//  - reloads the page when the board answers with other code than the page was loaded from.
(() => {
  const EVERY = 60000, SOON = 1500;
  const script = document.currentScript;
  const ASK = !!script && script.dataset.reload === "ask";   // a page with a form: ask before reloading
  let loadedFrom = null, last = null, note = "", waiting = false, timer = null;

  const token = () => { try { return TOKEN; } catch (e) { return ""; } };   // each page declares it in its own script
  const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
  // `abc1234` in a sentence becomes code, without ever reading the text as HTML.
  const sentence = (tag, cls, text) => {
    const n = el(tag, cls);
    String(text).split("`").forEach((part, i) => n.append(i % 2 ? el("code", null, part) : part));
    return n;
  };

  function box() {
    let d = document.querySelector(".appbar .boardver");
    if (d) return d;
    const bar = document.querySelector(".appbar"); if (!bar) return null;
    d = el("details", "boardver"); d.append(el("summary"), el("div", "pop"));
    const after = bar.querySelector(".spacer");
    if (after) after.after(d); else bar.append(d);
    document.addEventListener("click", e => { if (d.open && !d.contains(e.target)) d.open = false; });
    return d;
  }

  function draw(v) {
    last = v;
    const moved = loadedFrom !== null && v.running !== loadedFrom;   // only in ASK mode: the page is older than the board
    const show = v.message || v.restarting || waiting || moved || note;
    const d = show ? box() : document.querySelector(".appbar .boardver");
    if (!d) return;
    if (!show) { d.remove(); return; }
    const summary = d.querySelector("summary"), pop = d.querySelector(".pop");
    const open = d.open; pop.replaceChildren();
    if (waiting || v.restarting) {
      summary.textContent = "Board startet neu …";
      pop.append(el("p", "lead", "Das Board startet mit dem neuen Stand. Die Seite lädt neu, sobald es wieder antwortet."));
    } else if (moved) {
      summary.textContent = "Board neu gestartet";
      pop.append(sentence("p", "lead", "Das Board läuft jetzt auf `" + v.running + "`, diese Seite stammt noch von `" + loadedFrom + "`."));
      const b = el("button", "btn primary", "Seite neu laden"); b.type = "button"; b.onclick = () => location.reload();
      pop.append(b);
    } else {
      summary.textContent = v.behind ? "Board veraltet: " + (v.behind === 1 ? "1 Commit" : v.behind + " Commits") : "Board neu starten";
      if (v.message) pop.append(sentence("p", "lead", v.message + "."));
      if (v.blocked && v.blocked.length) {
        pop.append(el("p", null, "Aktualisieren geht hier nicht, es wird nichts verändert:"));
        const list = el("ul"); v.blocked.forEach(why => list.append(sentence("li", null, why))); pop.append(list);
        pop.append(el("p", null, "Am einfachsten läuft das Board aus einem eigenen, sauberen Checkout von " + (v.target || "main") + "."));
      }
      if (v.can_update || v.can_restart) {
        const b = el("button", "btn primary", v.can_update ? "Aktualisieren und neu starten" : "Neu starten"); b.type = "button";
        b.title = v.can_update ? "git merge --ff-only im Checkout des Boards, dann startet das Board neu"
          : "Im Checkout liegt schon neuerer Code: Das Board startet darauf neu";
        b.onclick = () => update(b);
        pop.append(b);
      }
      if (v.root) pop.append(el("p", "where", v.root));
    }
    if (note) pop.append(el("p", "err", note));
    if (v.error && !waiting) pop.append(sentence("p", "where", "Letzte Prüfung fehlgeschlagen: " + v.error + "."));
    d.open = open;
  }

  async function update(button) {
    button.disabled = true; note = "";
    try {
      const answer = await fetch("/api/update", { method: "POST", headers: { "Content-Type": "application/json", "X-Factory-Token": token() }, body: "{}" });
      if (answer.status === 403) return location.reload();   // the page is older than the board's token
      const res = await answer.json();
      if (res.error) note = res.error;
      else if (res.restarting) waiting = true;
      else note = res.message || "";
      if (res.version) last = res.version;
    } catch (e) { note = "Fehlgeschlagen: " + e.message; }
    draw(last);
    if (waiting) schedule(SOON);
  }

  async function look() {
    let v = null;
    try {
      const answer = await fetch("/api/version", { cache: "no-store" });
      if (answer.ok) v = await answer.json();
    } catch (e) { /* the board is restarting or away: ask again */ }
    if (v && !v.error_only) {
      if (loadedFrom === null) loadedFrom = v.running;
      // The board answers with other code than this page was loaded from: take the new page.
      if (v.running !== loadedFrom && !v.restarting && (waiting || !ASK)) return location.reload();
      if (waiting && !v.restarting && v.running === loadedFrom && Date.now() - waitingSince > 45000) {
        waiting = false; note = "Das Board ist nicht neu gestartet. Im Log des Boards steht, warum.";
      }
      draw(v);
    }
    schedule(waiting ? SOON : EVERY);
  }
  let waitingSince = 0;
  function schedule(ms) {
    if (waiting && !waitingSince) waitingSince = Date.now();
    if (!waiting) waitingSince = 0;
    clearTimeout(timer); timer = setTimeout(look, ms);
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", look); else look();
  document.addEventListener("visibilitychange", () => { if (!document.hidden) look(); });
})();
