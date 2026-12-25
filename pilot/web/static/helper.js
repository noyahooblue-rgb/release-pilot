(function () {
  "use strict";
  const { postJson, showToast } = window.rp;
  const { confirm, busy } = window.ui;
  const toast = document.getElementById("rp-helper-toast");

  const area = document.querySelector('#rp-manual-form [data-field="entries"]');
  const kept = "rp-typed:" + window.location.pathname;

  // A reload must not lose what the person has typed into the list.
  function reload() {
    if (area && area.value !== area.defaultValue)
      sessionStorage.setItem(kept, JSON.stringify([area.defaultValue, area.value]));
    window.location.reload();
  }
  const [before, typed] = JSON.parse(sessionStorage.getItem(kept) || "[]");
  sessionStorage.removeItem(kept); // for this one reload only: the order may have gone on
  if (area && typed !== undefined && before === area.defaultValue) area.value = typed;

  // Every button and form here does one call and then shows the new state.
  function run(target, action, where) {
    // What went wrong is shown next to what was pressed.
    const near = where || target.closest(".section")?.querySelector("[data-said]") || toast;
    target.addEventListener(target.tagName === "FORM" ? "submit" : "click", async (e) => {
      e.preventDefault();
      const button = target.tagName === "FORM" ? target.querySelector('button[type="submit"]') : target;
      try {
        if (await busy(button, action)) reload();
      } catch (err) {
        showToast(near, err.message, true);
      }
    });
  }

  document.querySelectorAll("[data-post]").forEach((b) => run(b, () => postJson(b.dataset.post)));

  document.querySelectorAll("[data-adopt]").forEach((b) =>
    run(b, () => postJson("/api/helper/adopt", JSON.parse(b.dataset.adopt))));

  const connect = document.querySelector("[data-connect]");
  if (connect) {
    run(connect, async () => {
      const ask = connect.dataset.confirmText;
      if (!ask || (await confirm({ title: "重新生成连接码", lead: ask, confirmText: "重新生成" }))) {
        const box = document.getElementById("rp-code");
        const { code } = await postJson("/api/helper/connect");
        box.querySelector("input").value = window.location.origin + "#" + code;
        box.hidden = false;
        box.querySelector("input").select();
      }
      return false; // stay: the code is shown only once
    });
  }

  const signIn = document.getElementById("rp-sign-in-form");
  if (signIn) run(signIn, () => postJson("/api/helper/sign-in", { url: signIn.querySelector("input").value }));

  const record = document.getElementById("rp-record-form");
  if (record) run(record, () => postJson("/api/helper/record", Object.fromEntries(new FormData(record))));

  const check = document.getElementById("rp-check-form");
  if (check) {
    run(check, () => {
      const columns = {};
      check.querySelectorAll("[data-column]").forEach((el) => { columns[el.dataset.column] = el.value; });
      return postJson("/api/helper/check", {
        job_id: Number(check.dataset.jobId),
        columns,
      });
    }, document.getElementById("rp-check-toast"));
  }

  const query = document.getElementById("rp-helper-query");
  if (query) {
    run(query, () => postJson("/api/orders/" + encodeURIComponent(query.dataset.orderId) + "/helper-query"));
  }

  const fill = document.getElementById("rp-use-draft");
  if (fill) {
    fill.addEventListener("click", async () => {
      if (area.value.trim() && !(await confirm({ title: "替换表格里的内容", lead: "表格里已有内容，会换成助手查到的。", confirmText: "替换" }))) return;
      area.value = document.getElementById("rp-draft").value;
      const box = document.getElementById("rp-draft-check");
      const tick = box.querySelector("input[type=checkbox]");
      tick.checked = false; // these rows have not been compared yet
      tick.required = true;
      box.querySelector("input[type=hidden]").dataset.field = "helper_job";
      area.focus();
    });
  }

  const open = document.querySelector("[data-job]");
  if (open) {
    const note = open.querySelector("[data-job-state]");
    const look = async () => {
      try {
        const resp = await fetch("/api/helper/jobs/" + open.dataset.job, { credentials: "same-origin" });
        if (resp.ok) {
          const { job, helper } = await resp.json();
          if (job.state === "DONE" || job.state === "FAILED") return reload();
          note.textContent = helper !== "online" ? "助手没有运行，请双击“启动助手.bat”"
            : job.state === "QUEUED" ? "等助手开始" : "助手正在做";
        }
      } catch (_e) {
        note.textContent = "连不上发版平台，正在重试";
      }
      setTimeout(look, 2000);
    };
    look();
  }
})();
