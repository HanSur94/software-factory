// Look and language of every board page, in three parts that the browser keeps:
//  - the mode: auto (follows the system), light or dark. The switch in the app bar sets it.
//  - the theme: the house look or Nachtschicht. Chosen on the settings page; every theme has a light and a dark side.
//  - the language: German or English. The switch next to the mode sets it; without a choice the browser's language
//    decides. The texts are in factory/i18n/<language>.json; the board puts them in front of this script
//    (window.SF_I18N, factory/i18n.py). A page that is translated says so with <html data-i18n>; every other page
//    stays German and shows no language switch.
// Loaded in <head> without defer, so the saved choice is applied before the page paints.
(() => {
  const MODE = "sf-theme", STYLE = "sf-style", LANG = "sf-lang";
  const MODES = ["auto", "light", "dark"];
  const STYLES = { standard: "Standard", night: "Nachtschicht" };
  const get = (k, fallback) => { try { return localStorage.getItem(k) || fallback; } catch (e) { return fallback; } };
  const put = (k, v) => { try { localStorage.setItem(k, v); } catch (e) { /* the choice then lasts until reload */ } };

  // A browser that chose "Nacht" in the app bar before keeps that look: dark mode in the Nachtschicht theme.
  if (get(MODE, "") === "night") { put(MODE, "dark"); put(STYLE, "night"); }

  const mode = () => { const m = get(MODE, "auto"); return MODES.includes(m) ? m : "auto"; };
  const style = () => { const s = get(STYLE, "standard"); return s in STYLES ? s : "standard"; };

  // Nachtschicht sets its text in Inter Tight: the font is fetched only for that theme.
  // display=optional: no jump to a late font; once cached it shows from the first paint.
  const font = () => {
    if (document.getElementById("sf-night-font")) return;
    const l = document.createElement("link"); l.id = "sf-night-font"; l.rel = "stylesheet";
    l.href = "https://fonts.googleapis.com/css2?family=Inter+Tight:wght@400;500;600;700&display=optional";
    document.head.append(l);
  };
  const apply = () => {
    const root = document.documentElement, m = mode(), s = style();
    if (m === "auto") delete root.dataset.theme; else root.dataset.theme = m;
    if (s === "standard") delete root.dataset.style; else root.dataset.style = s;
    if (s === "night") font();
  };
  apply();

  const ICON = {
    auto: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><rect x="1.75" y="2.75" width="12.5" height="8.5" rx="1.5"/><path d="M5.5 13.75h5M8 11.25v2.5"/></svg>',
    light: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><circle cx="8" cy="8" r="2.75"/><path d="M8 1.5v1.5M8 13v1.5M1.5 8H3M13 8h1.5M3.4 3.4l1.06 1.06M11.54 11.54l1.06 1.06M3.4 12.6l1.06-1.06M11.54 4.46l1.06-1.06"/></svg>',
    dark: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"><path d="M13.5 9.6A5.75 5.75 0 0 1 6.4 2.5a5.75 5.75 0 1 0 7.1 7.1Z"/></svg>',
  };

  // ---- language ----
  const LANGS = { de: "Deutsch", en: "English" };   // each in its own language, so the names need no translation
  const TEXTS = window.SF_I18N || {};
  const translated = document.documentElement.hasAttribute("data-i18n");
  const browser = () => String(navigator.language || "");
  const lang = () => {
    if (!translated) return "de";
    const l = get(LANG, "");
    return l in LANGS ? l : /^de\b/i.test(browser()) ? "de" : "en";
  };
  // How numbers and times are written: the reader's own English where the browser has one.
  const locale = () => lang() === "de" ? "de-DE" : /^en\b/i.test(browser()) ? browser() : "en-US";
  const has = key => key in (TEXTS[lang()] || {});
  // {name} is put in as it is, {gb:1} is a number with one decimal place. A key without a text comes back as the key.
  const t = (key, values) => {
    const text = (TEXTS[lang()] || {})[key];
    if (text == null) return key;
    return text.replace(/\{(\w+)(?::(\d))?\}/g, (all, name, digits) => {
      const v = (values || {})[name];
      if (v == null) return all;
      if (digits == null) return String(v);
      return Number(v).toLocaleString(locale(), { minimumFractionDigits: +digits, maximumFractionDigits: +digits, useGrouping: false });
    });
  };
  // A text that counts: <key>.one for exactly one, <key>.other for every other number.
  const tn = (key, n, values) => t(key + (n === 1 ? ".one" : ".other"), { n, ...values });
  // Static markup: data-i18n="key" is the element's text, data-i18n-attr="title:key;aria-label:key" its attributes.
  const texts = root => {
    document.documentElement.lang = lang();
    const within = root || document;
    within.querySelectorAll("[data-i18n]").forEach(e => { if (e.dataset.i18n) e.textContent = t(e.dataset.i18n); });
    within.querySelectorAll("[data-i18n-attr]").forEach(e => e.dataset.i18nAttr.split(";").forEach(pair => {
      const [attr, key] = pair.split(":").map(x => x.trim());
      if (attr && key) e.setAttribute(attr, t(key));
    }));
  };

  const mark = () => {
    document.querySelectorAll(".themes button[data-t]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.t === mode())));
    document.querySelectorAll(".themes button[data-lang]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.lang === lang())));
  };
  // The switches' own texts, in the language of the page.
  const label = () => {
    document.querySelectorAll(".themes[data-group]").forEach(g => g.setAttribute("aria-label", t(g.dataset.group)));
    document.querySelectorAll(".themes button[data-t]").forEach(b => {
      b.title = t("theme." + b.dataset.t + ".title"); b.querySelector("span").textContent = t("theme." + b.dataset.t);
    });
  };
  const speak = () => { texts(); label(); mark(); dispatchEvent(new CustomEvent("sf-lang")); };   // a page draws its own texts again on sf-lang
  const setLang = l => { if (l in LANGS) { put(LANG, l); speak(); } };

  function mount() {
    const bar = document.querySelector(".appbar");
    if (!bar || bar.querySelector(".themes")) return;
    const group = name => { const g = document.createElement("div"); g.className = "themes"; g.setAttribute("role", "group"); g.dataset.group = name; return g; };
    const box = group("theme.group");
    for (const m of MODES) {
      const b = document.createElement("button"); b.type = "button"; b.dataset.t = m;
      b.innerHTML = ICON[m] + "<span></span>";
      b.onclick = () => { put(MODE, m); apply(); mark(); };
      box.append(b);
    }
    bar.append(box);
    if (translated) {
      const langs = group("lang.group");
      for (const l in LANGS) {
        const b = document.createElement("button"); b.type = "button"; b.dataset.lang = l; b.lang = l; b.title = LANGS[l];
        b.textContent = l.toUpperCase(); b.onclick = () => setLang(l);
        langs.append(b);
      }
      bar.append(langs);
    }
    texts(); label(); mark();
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", mount); else mount();
  // Another tab changed mode, theme or language: follow it.
  addEventListener("storage", e => { if (e.key === MODE || e.key === STYLE) { apply(); mark(); } else if (e.key === LANG) speak(); });

  // For the settings page: read and set the theme.
  window.sfTheme = { styles: STYLES, style, setStyle: s => { if (s in STYLES) { put(STYLE, s); apply(); } } };
  // For every page: its texts.
  window.sfI18n = { t, tn, has, lang, locale, langs: LANGS, set: setLang, apply: texts };
})();
