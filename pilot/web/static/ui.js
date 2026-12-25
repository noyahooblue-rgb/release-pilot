// The parts that every page shares: theme, hints, dialogs, toasts, busy buttons. Loaded before the others.
(function () {
  "use strict";
  const root = document.documentElement;
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const css = (name) => getComputedStyle(root).getPropertyValue(name).trim();
  const ms = (name) => (reduced ? 1 : parseFloat(css(name)) || 1);

  function icon(name) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", "i");
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", "/static/icons.svg#" + name);
    svg.append(use);
    return svg;
  }

  function make(tag, className, ...children) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    el.append(...children);
    return el;
  }

  // ---------- theme ----------
  const themeBtn = document.getElementById("btn-theme");
  if (themeBtn) {
    const isDark = () => (root.dataset.theme || (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light")) === "dark";
    const show = () => {
      themeBtn.replaceChildren(icon(isDark() ? "sun" : "moon"));
      const label = isDark() ? "切换到浅色模式" : "切换到深色模式";
      themeBtn.setAttribute("aria-label", label);
      themeBtn.dataset.tip = label;
    };
    themeBtn.addEventListener("click", () => {
      root.classList.add("theme-switching");
      root.dataset.theme = isDark() ? "light" : "dark";
      try { localStorage.setItem("vr-theme", root.dataset.theme); } catch (_e) { /* not kept then */ }
      show();
      requestAnimationFrame(() => requestAnimationFrame(() => root.classList.remove("theme-switching")));
    });
    show();
  }

  // ---------- menu ----------
  document.querySelectorAll("[data-menu]").forEach((button) => {
    const menu = document.getElementById(button.dataset.menu);
    const set = (open) => {
      menu.classList.toggle("is-open", open);
      button.setAttribute("aria-expanded", String(open));
    };
    button.addEventListener("click", () => {
      const open = !menu.classList.contains("is-open");
      set(open);
      if (open) menu.querySelector("button").focus({ preventScroll: true });
    });
    document.addEventListener("pointerdown", (e) => {
      if (!menu.contains(e.target) && !button.contains(e.target)) set(false);
    });
    menu.addEventListener("focusout", (e) => {
      if (e.relatedTarget && !menu.contains(e.relatedTarget) && e.relatedTarget !== button) set(false);
    });
    menu.parentElement.addEventListener("keydown", (e) => {
      if (e.key !== "Escape" || !menu.classList.contains("is-open")) return;
      set(false);
      button.focus();
    });
  });

  // ---------- hints ----------
  let tip = null;
  let tipFor = null;
  let tipTimer = 0;
  function showTip(el) {
    if (!tip) {
      tip = make("div", "tip");
      tip.id = "ui-tip";
      tip.setAttribute("role", "tooltip");
      document.body.append(tip);
    }
    tipFor = el;
    tip.textContent = el.dataset.tip;
    const at = el.getBoundingClientRect();
    const { offsetWidth: w, offsetHeight: h } = tip;
    // Whole pixels: text on half a pixel looks blurred on a scaled display.
    tip.style.left = Math.round(Math.max(8, Math.min(innerWidth - w - 8, at.left + at.width / 2 - w / 2))) + "px";
    tip.style.top = Math.round(at.top - h - 8 < 8 ? at.bottom + 8 : at.top - h - 8) + "px";
    tip.classList.add("is-on");
    el.setAttribute("aria-describedby", tip.id);
  }
  function hideTip() {
    clearTimeout(tipTimer);
    if (tip) tip.classList.remove("is-on");
    if (tipFor) tipFor.removeAttribute("aria-describedby");
    tipFor = null;
  }
  document.addEventListener("pointerover", (e) => {
    const el = e.target.closest("[data-tip]");
    if (el === tipFor) return;
    hideTip();
    if (el) tipTimer = setTimeout(showTip, parseFloat(css("--delay-tip")) || 350, el);
  });
  document.addEventListener("focusin", (e) => {
    const el = e.target.closest("[data-tip]");
    if (el && el.matches(":focus-visible")) showTip(el);
  });
  document.addEventListener("focusout", hideTip);
  document.addEventListener("pointerdown", hideTip);
  window.addEventListener("scroll", hideTip, true);

  // ---------- toasts ----------
  const toasts = make("div", "toasts");
  toasts.setAttribute("aria-live", "polite");
  document.body.append(toasts);
  function toast(text, tone) {
    const el = make("div", "", icon(tone === "danger" ? "alert-circle" : "check-circle"), make("span", "", text));
    el.dataset.tone = tone || "sealed";
    toasts.append(el);
    el.animate(
      [{ opacity: 0, transform: reduced ? "none" : "translateY(-8px)" }, { opacity: 1, transform: "none" }],
      { duration: ms("--dur-s"), easing: css("--ease-enter") },
    );
    setTimeout(() => {
      el.animate([{ opacity: 1 }, { opacity: 0 }], { duration: ms("--dur-s-out"), fill: "forwards" }).onfinish = () => el.remove();
    }, 3500);
  }

  // Every write ends in a new page; what was done is said there.
  const FLASH = "rp-flash";
  function reload(said) {
    try {
      if (said) sessionStorage.setItem(FLASH, said);
    } catch (_e) { /* then without the words */ }
    window.location.reload();
  }
  try {
    const said = sessionStorage.getItem(FLASH);
    sessionStorage.removeItem(FLASH);
    if (said) toast(said);
  } catch (_e) { /* no storage */ }

  // ---------- dialogs ----------
  // Resolves to true or false. ``requireText``: the button works only once this very text is typed;
  // the dialog then resolves to the text. The focus never starts on a dangerous button.
  function confirm({ title, lead, confirmText, cancelText, danger, requireText }) {
    return new Promise((resolve) => {
      const before = document.activeElement;
      const scrim = make("div", "modal-scrim");
      const heading = make("h2", "", title);
      heading.id = "ui-dialog-title";
      const head = make("div", "modal-head", heading);
      if (lead) head.append(make("p", "lead pre", lead));
      const cancel = make("button", "btn", cancelText || "取消");
      const ok = make("button", "btn " + (danger ? "btn-danger" : "btn-primary"), confirmText);
      cancel.type = ok.type = "button";
      const modal = make("div", "modal", head);
      let input = null;
      if (requireText) {
        input = make("input");
        input.type = "text";
        input.autocomplete = "off";
        input.spellcheck = false;
        const field = make("span", "field", input);
        const name = make("span", "mono fname", requireText);
        const wrong = make("span", "msg err");
        wrong.setAttribute("aria-live", "polite");
        const label = make("label", "lf", make("span", "", "输入完整版本号 ", name), field, wrong);
        modal.append(make("div", "modal-body", label));
        ok.disabled = true;
        // Typed by hand, not pasted: the point is that the person reads it.
        ["paste", "drop"].forEach((kind) => input.addEventListener(kind, (e) => e.preventDefault()));
        input.addEventListener("input", () => {
          const typed = input.value.trim();
          ok.disabled = typed !== requireText;
          const off = typed !== "" && !requireText.startsWith(typed);
          field.classList.toggle("is-invalid", off);
          wrong.replaceChildren(...(off ? [icon("alert-circle"), "和版本号不一致"] : []));
        });
      }
      modal.append(make("div", "acts", cancel, ok));
      modal.setAttribute("role", "alertdialog");
      modal.setAttribute("aria-modal", "true");
      modal.setAttribute("aria-labelledby", heading.id);
      document.body.append(scrim, modal);
      (input || cancel).focus();
      scrim.animate([{ opacity: 0 }, { opacity: 1 }], { duration: ms("--dur-m") });
      modal.animate(
        [{ opacity: 0, transform: reduced ? "none" : "translateY(10px) scale(.98)" }, { opacity: 1, transform: "none" }],
        { duration: ms("--dur-m"), easing: css("--ease-enter") },
      );
      let closed = false;
      const close = (answer) => {
        if (closed) return;
        closed = true;
        document.removeEventListener("keydown", onKey, true);
        const out = { duration: ms("--dur-m-out"), easing: css("--ease-exit"), fill: "forwards" };
        scrim.animate([{ opacity: 1 }, { opacity: 0 }], out);
        modal.animate([{ opacity: 1 }, { opacity: 0 }], out).onfinish = () => {
          scrim.remove();
          modal.remove();
        };
        if (before && before.isConnected) before.focus({ preventScroll: true });
        resolve(answer);
      };
      const yes = () => { if (!ok.disabled) close(input ? input.value.trim() : true); };
      const onKey = (e) => {
        if (e.key === "Escape") {
          e.stopPropagation();
          close(false);
        } else if (e.key === "Enter" && e.target === input) {
          e.preventDefault();
          yes();
        } else if (e.key === "Tab") {
          const stops = [input, cancel, ok].filter((el) => el && !el.disabled);
          const next = stops.indexOf(document.activeElement) + (e.shiftKey ? -1 : 1);
          e.preventDefault();
          stops[(next + stops.length) % stops.length].focus();
        }
      };
      document.addEventListener("keydown", onKey, true);
      scrim.addEventListener("click", () => close(false));
      cancel.addEventListener("click", () => close(false));
      ok.addEventListener("click", yes);
    });
  }

  // ---------- busy buttons ----------
  // Runs ``work`` while the button turns and cannot be pressed again. An answer means that the page is
  // about to be left, so the button stays as it is; without one, or after an error, it comes back.
  async function busy(button, work) {
    if (!button || button.getAttribute("aria-busy") === "true") return undefined;
    const kept = [...button.childNodes];
    const width = button.offsetWidth;
    button.style.minWidth = width + "px";
    button.setAttribute("aria-busy", "true");
    button.disabled = true;
    button.replaceChildren(make("span", "busy-ring"), button.textContent.trim());
    let answer;
    try {
      answer = await work();
      return answer;
    } finally {
      if (!answer) {
        button.replaceChildren(...kept);
        button.removeAttribute("aria-busy");
        button.disabled = false;
        button.style.minWidth = "";
      }
    }
  }

  // navigator.clipboard is missing here: inside the company the page comes over plain http.
  function copy(el) {
    el.select();
    return document.execCommand("copy");
  }

  document.querySelectorAll("[data-copy-for]").forEach((button) => {
    button.addEventListener("click", () => {
      const done = copy(document.getElementById(button.dataset.copyFor));
      if (!done) return toast("复制不了，文字已选中，请按 Ctrl+C", "danger");
      const kept = [...button.childNodes];
      if (button.dataset.done) return undefined;
      button.dataset.done = "1";
      const tick = icon("check");
      button.replaceChildren(tick, ...(button.textContent.trim() ? ["已复制"] : []));
      tick.animate([{ opacity: 0, transform: reduced ? "none" : "scale(.6)" }, { opacity: 1, transform: "none" }], { duration: ms("--dur-s"), easing: css("--ease-enter") });
      setTimeout(() => {
        button.replaceChildren(...kept);
        delete button.dataset.done;
      }, 1600);
      return undefined;
    });
  });

  // ---------- picking a file, or dropping it on its own row ----------
  document.querySelectorAll(".file-pick").forEach((box) => {
    const input = box.querySelector('input[type="file"]');
    const name = box.querySelector(".nm");
    const nothing = name.textContent;
    const show = () => {
      const files = [...input.files];
      box.classList.toggle("has-file", files.length > 0);
      name.textContent = files.length ? files.map((f) => f.name).join("、") : nothing;
    };
    input.addEventListener("change", show);
    box.addEventListener("dragover", (e) => {
      e.preventDefault();
      box.classList.add("is-over");
    });
    box.addEventListener("dragleave", (e) => {
      if (!box.contains(e.relatedTarget)) box.classList.remove("is-over");
    });
    box.addEventListener("drop", (e) => {
      e.preventDefault();
      box.classList.remove("is-over");
      const files = [...e.dataTransfer.files];
      if (!files.length) return;
      const wanted = input.accept ? files.filter((f) => f.name.toLowerCase().endsWith(input.accept)) : files;
      if (!wanted.length) return toast("这里只收 " + input.accept + " 文件", "danger");
      if (!input.multiple && files.length > 1) return toast("这里一次放一个文件", "danger");
      const taken = new DataTransfer();
      wanted.forEach((f) => taken.items.add(f));
      input.files = taken.files;
      input.dispatchEvent(new Event("change", { bubbles: true }));
      return undefined;
    });
    show();
  });
  // A file dropped beside its row must not replace the page and what was typed.
  // Words that are dragged into a field are left alone.
  ["dragover", "drop"].forEach((kind) => document.addEventListener(kind, (e) => {
    if (e.dataTransfer.types.includes("Files")) e.preventDefault();
  }));

  // "Back" shows the page as it was left, turning buttons included.
  window.addEventListener("pageshow", (e) => { if (e.persisted) window.location.reload(); });

  window.ui = { icon, toast, reload, confirm, busy };
})();
