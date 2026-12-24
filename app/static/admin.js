"use strict";
// Small behaviours shared by every admin page. The pages work without it,
// except for copying and for the store status in the header.
document.addEventListener("DOMContentLoaded", () => {
  // Times arrive as UTC text; show them in the reader's own time zone.
  for (const t of document.querySelectorAll("time[data-ts]")) {
    const d = new Date(Number(t.dataset.ts) * 1000);
    t.title = d.toString();
    t.textContent = d.toLocaleString(undefined, {
      year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
    });
  }

  for (const form of document.querySelectorAll("form[data-confirm]")) {
    form.addEventListener("submit", (e) => { if (!confirm(form.dataset.confirm)) e.preventDefault(); });
  }
  for (const s of document.querySelectorAll("select[data-autosubmit]")) {
    s.addEventListener("change", () => s.form.submit());
    const save = s.form.querySelector("button");
    if (save) save.hidden = true;
  }

  for (const b of document.querySelectorAll("button[data-copy]")) {
    b.addEventListener("click", async () => {
      const code = b.parentElement.querySelector("code");
      let done = false;
      try {
        await navigator.clipboard.writeText(code.textContent);
        done = true;
      } catch (e) { // no clipboard API over plain http on the LAN
        getSelection().selectAllChildren(code);
        done = document.execCommand("copy");
      }
      b.textContent = done ? "Copied" : "Press Ctrl+C";
      setTimeout(() => { b.textContent = "Copy"; }, 2000);
    });
  }

  const store = document.getElementById("store");
  fetch("/status").then((r) => r.json()).then((s) => {
    store.className = s.ok ? "ok" : "bad";
    store.textContent = `${s.detail}, ${s.api_key ? "API key set" : "no API key set"}`;
    store.title = s.url;
  }).catch(() => { store.textContent = ""; });
});
