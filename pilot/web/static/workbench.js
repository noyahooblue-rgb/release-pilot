(function () {
  "use strict";
  const { icon, reload, confirm, busy } = window.ui;

  // CSRF token handed out at login (cookie readable by this page only); every write sends it back.
  function csrfToken() {
    const m = document.cookie.match(/(?:^|;\s*)rp_csrf=([^;]+)/);
    return m ? decodeURIComponent(m[1]) : "";
  }

  // Offers the login in another tab, so that nothing on this page is lost. Returns what to say here.
  async function signedOut() {
    const again = await confirm({
      title: "登录已过期",
      lead: "这一页上填的内容还在。在新标签页重新登录，再回到这里提交一次。",
      confirmText: "去登录",
      cancelText: "留在这里",
    });
    if (again) window.open("/", "_blank");
    return new Error("登录已过期，重新登录后再提交一次");
  }

  async function postJson(url, payload) {
    const resp = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken() },
      body: JSON.stringify(payload || {}),
    });
    const data = await resp.json().catch(() => ({}));
    if (resp.status === 401 && url !== "/api/login") throw await signedOut();
    if (!resp.ok) {
      const err = new Error(data.detail || data.message || "操作失败（HTTP " + resp.status + "）");
      err.question = data.question; // the server wants a yes before it goes on
      throw err;
    }
    return data;
  }

  function showToast(el, msg, isError) {
    if (!el) return;
    el.className = "msg " + (isError ? "err" : isError === false ? "ok" : "info");
    el.setAttribute("role", isError ? "alert" : "status");
    el.replaceChildren(...(isError === undefined ? [] : [icon(isError ? "alert-circle" : "check-circle")]));
    const text = document.createElement("span");
    text.textContent = msg;
    el.append(text);
    if (isError) el.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }

  window.rp = { postJson, showToast }; // for the other scripts of these pages

  const loginForm = document.getElementById("rp-login-form");
  if (loginForm) {
    loginForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const toast = document.getElementById("rp-login-toast");
      const username = document.getElementById("rp-login-user").value.trim();
      const password = document.getElementById("rp-login-pass").value;
      try {
        await busy(e.submitter, () => postJson("/api/login", { username, password }));
        window.location.reload();
      } catch (err) {
        showToast(toast, err.message, true);
        const field = document.getElementById("rp-login-pass");
        field.select();
        field.parentElement.classList.remove("shake");
        void field.parentElement.offsetWidth; // start the movement again
        field.parentElement.classList.add("shake");
      }
    });
  }

  const logoutBtn = document.getElementById("rp-logout-btn");
  if (logoutBtn) {
    logoutBtn.addEventListener("click", async () => {
      await postJson("/api/logout", {});
      window.location.reload();
    });
  }

  const createForm = document.getElementById("rp-create-order-form");
  if (createForm) {
    const panel = document.getElementById("rp-create-section");
    const opener = document.getElementById("rp-create-open");
    const show = (open) => {
      panel.hidden = !open;
      opener.setAttribute("aria-expanded", String(open));
      if (open) document.getElementById("rp-version-name").focus();
      else opener.focus();
    };
    opener.addEventListener("click", () => show(panel.hidden));
    document.getElementById("rp-create-close").addEventListener("click", () => show(false));
    panel.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !e.isComposing) show(false);
    });
    createForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const toast = document.getElementById("rp-create-toast");
      const verInput = document.getElementById("rp-version-name");
      const version_name = verInput.value.trim();
      const batch = document.getElementById("rp-batch").value.trim();
      const letters = createForm.querySelectorAll('input[name="letter"]');
      if (!version_name) {
        showToast(toast, "请输入目标版本号", true);
        return;
      }
      try {
        const wanted = {
          version_name,
          plan: batch ? { batch } : {},
          letters: letters.length ? [...letters].filter((x) => x.checked).map((x) => x.value) : null,
        };
        const order = await busy(e.submitter, () =>
          postJson("/api/orders", { ...wanted, ask: true }).catch(async (err) => {
            if (!err.question) throw err;
            const sure = await confirm({ title: "批次填对了吗？", lead: err.question, confirmText: "没有填错，创建", cancelText: "回去改" });
            return sure ? postJson("/api/orders", wanted) : null;
          }));
        if (!order) return;
        window.location.href = "/orders/" + encodeURIComponent(order.id);
      } catch (err) {
        showToast(toast, err.message, true);
      }
    });
  }

  document.querySelectorAll(".rp-manual-action-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const orderId = btn.dataset.orderId;
      const action = btn.dataset.action;
      const confirmText = btn.dataset.confirmText || "";
      const name = btn.textContent.trim();
      if (confirmText && !(await confirm({ title: name, lead: confirmText, confirmText: name, danger: action === "cancel" }))) return;
      const toast = document.getElementById("rp-detail-toast");
      try {
        await busy(btn, () => postJson("/api/orders/" + encodeURIComponent(orderId) + "/action", {
          action,
          confirm: confirmText !== "",
          seen_attempt: btn.dataset.seenAttempt ? Number(btn.dataset.seenAttempt) : null,
        }));
        reload(action === "cancel" ? "已中止" : "");
      } catch (err) {
        showToast(toast, err.message, true);
      }
    });
  });

  document.querySelectorAll(".rp-attach-build-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const toast = document.getElementById("rp-detail-toast");
      const input = document.getElementById("rp-build-id");
      try {
        await busy(btn, () => postJson("/api/orders/" + encodeURIComponent(btn.dataset.orderId) + "/attach-build", {
          build_id: input ? input.value : "",
        }));
        reload("已回填构建编号");
      } catch (err) {
        showToast(toast, err.message, true);
      }
    });
  });

  function uploadFile(orderId, file, onProgress, name) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest(); // fetch() cannot report upload progress
      xhr.open("PUT", "/api/orders/" + encodeURIComponent(orderId) + "/files/" + encodeURIComponent(name || file.name));
      xhr.setRequestHeader("X-CSRF-Token", csrfToken());
      xhr.upload.onprogress = (e) => {
        if (e.lengthComputable) onProgress(Math.floor((e.loaded / e.total) * 100));
      };
      xhr.onerror = () => reject(new Error("上传中断，请重传"));
      xhr.onload = () => {
        if (xhr.status < 300) return resolve();
        if (xhr.status === 401) return signedOut().then(reject);
        let detail = "上传失败（HTTP " + xhr.status + "）";
        try {
          detail = JSON.parse(xhr.responseText).detail || detail;
        } catch (_e) {
          /* keep the generic text */
        }
        reject(new Error(detail));
      };
      xhr.send(file);
    });
  }

  // What was typed and not sent yet survives a reload and a closed browser, on this computer only.
  // ``round`` changes when the order was sent back, so that an old text does not come back with it.
  function keepDraft(form, step, round) {
    const key = "rp-draft:" + form.dataset.orderId + ":" + step;
    const fields = [...form.querySelectorAll("[data-field], [data-build-id], [data-without], select[data-letter]")]
      .filter((el) => !el.readOnly && el.type !== "hidden" && !["helper_checked", "confirmed", "unverified_ok"]
        .includes(el.dataset.field)); // a person says these about what is there now, not about last time
    const names = fields.map((el) => {
      const group = el.closest("[data-pipeline]");
      const { field, letter, without } = el.dataset;
      return [group ? group.dataset.pipeline : "", field || letter || without || "", el.tagName, el.type].join("|");
    });
    const value = (el) => (el.type === "checkbox" ? el.checked : el.value);
    // The server's own text: when that changed, what was typed belongs to something else.
    const start = fields.map((el) => {
      if (el.type === "checkbox") return el.defaultChecked;
      if (el.tagName === "SELECT") return ([...el.options].find((o) => o.defaultSelected) || el.options[0]).value;
      return el.defaultValue;
    });
    let kept = null;
    try {
      kept = JSON.parse(localStorage.getItem(key) || "null");
    } catch (_e) {
      /* unreadable: start afresh */
    }
    const restored = [];
    if (kept && kept.round === round) {
      fields.forEach((el, i) => {
        const was = kept.fields[names[i]];
        if (!was || was[0] !== start[i] || was[1] === start[i]) return;
        if (el.tagName === "SELECT" && ![...el.options].some((o) => o.value === was[1])) return;
        if (el.type === "checkbox") el.checked = was[1];
        else el.value = was[1];
        restored.push(el);
      });
    }
    form.addEventListener("input", () => {
      const now = {};
      fields.forEach((el, i) => {
        if (value(el) !== start[i]) now[names[i]] = [start[i], value(el)];
      });
      try {
        localStorage.setItem(key, JSON.stringify({ round, fields: now }));
      } catch (_e) {
        /* no room or not allowed: then there is no draft */
      }
    });
    return { restored: restored.length, drop: () => localStorage.removeItem(key) };
  }

  const manualForm = document.getElementById("rp-manual-form");
  if (manualForm) {
    const draft = keepDraft(manualForm, manualForm.dataset.step, manualForm.dataset.round);
    if (draft.restored) {
      const note = document.createElement("div");
      note.className = "banner";
      note.dataset.tone = "primary";
      const words = document.createElement("div");
      words.textContent = "已带出上次填了还没提交的内容。选过的本地文件要重新选。";
      note.append(icon("undo"), words);
      const clear = document.createElement("button");
      clear.type = "button";
      clear.className = "btn btn-sm";
      clear.textContent = "不要了，清空";
      clear.addEventListener("click", () => {
        draft.drop();
        window.location.reload();
      });
      note.append(clear);
      manualForm.prepend(note);
    }
    const sent = new Map(); // picker -> [file, name]: a refused form does not upload the same file again
    const uploadOnce = async (picker, file, name) => {
      try {
        await file.slice(0, 1).arrayBuffer();
      } catch (_e) {
        // The file on the disk is another one than when it was picked; the browser refuses to read it.
        throw new Error(file.name + " 选好之后又变过，或者已经不在原处，请重新选一次");
      }
      const before = sent.get(picker);
      if (before && before[0] === file) return;
      const toast = document.getElementById("rp-manual-toast");
      const bar = document.getElementById("rp-upload-bar");
      bar.hidden = false;
      try {
        await uploadFile(manualForm.dataset.orderId, file, (pct) => {
          bar.firstElementChild.style.setProperty("--p", pct / 100);
          showToast(toast, "正在上传 " + file.name + "：" + pct + "%");
        }, name);
      } finally {
        bar.hidden = true;
        bar.firstElementChild.style.setProperty("--p", 0);
      }
      if (!picker.multiple) sent.set(picker, [file, name]);
    };
    // Values to copy into another system: one click selects the whole of it.
    manualForm.querySelectorAll("input[readonly], textarea[readonly]").forEach((el) => {
      el.addEventListener("click", () => el.select());
    });
    manualForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const toast = document.getElementById("rp-manual-toast");
      const button = manualForm.querySelector('button[type="submit"]');
      const data = {};
      manualForm.querySelectorAll("[data-field]").forEach((el) => {
        data[el.dataset.field] = el.type === "checkbox" ? el.checked : el.value;
      });
      try {
        await busy(button, async () => {
          for (const group of manualForm.querySelectorAll("[data-pipeline]")) {
            const files = {};
            group.querySelectorAll("select").forEach((el) => {
              files[el.dataset.letter] = el.value;
            });
            for (const picker of group.querySelectorAll('input[type="file"]')) {
              const file = picker.files[0];
              if (!file) continue;
              // The archives of two sub-versions often have the same file name.
              const name = [group.dataset.pipeline, picker.dataset.letter, file.name].filter(Boolean).join("_");
              await uploadOnce(picker, file, name);
              files[picker.dataset.letter] = name;
            }
            data.builds = data.builds || {};
            data.builds[group.dataset.pipeline] = {
              build_id: (group.querySelector("[data-build-id]") || { value: "" }).value,
              files,
              without: [...group.querySelectorAll("[data-without]:checked")].map((el) => el.dataset.without),
            };
          }
          const picker = data.builds ? null : manualForm.querySelector('input[type="file"]');
          for (const file of picker ? picker.files : []) {
            await uploadOnce(picker, file, file.name);
            if (!picker.multiple) data.file = file.name;
          }
          showToast(toast, "正在核对");
          return postJson("/api/orders/" + encodeURIComponent(manualForm.dataset.orderId) + "/manual-result", {
            step: manualForm.dataset.step,
            data,
          });
        });
        draft.drop();
        reload("核对通过，已提交");
      } catch (err) {
        showToast(toast, err.message, true);
      }
    });
  }

  document.querySelectorAll(".rp-item-form").forEach((form) => {
    const input = form.querySelector("input");
    const draft = input && keepDraft(form, form.dataset.taskId + ":" + form.dataset.item, form.dataset.round);
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!input && !(await confirm({ title: "撤回核对记录", lead: form.dataset.item + " 会变回没有核对。", confirmText: "撤回" }))) return;
      try {
        await busy(e.submitter, () => postJson(
          "/api/orders/" + encodeURIComponent(form.dataset.orderId) +
            "/tasks/" + encodeURIComponent(form.dataset.taskId) + "/items",
          { item: form.dataset.item, who: input ? input.value : "", round: Number(form.dataset.round) },
        ));
        if (draft) draft.drop();
        reload(input ? "已记录 " + form.dataset.item : "已撤回");
      } catch (err) {
        showToast(form.nextElementSibling, err.message, true);
      }
    });
  });

  document.querySelectorAll(".rp-task-form").forEach((taskForm) => {
    const draft = keepDraft(taskForm, taskForm.dataset.taskId, taskForm.dataset.round);
    taskForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await busy(e.submitter, () => postJson(
          "/api/orders/" + encodeURIComponent(taskForm.dataset.orderId) +
            "/tasks/" + encodeURIComponent(taskForm.dataset.taskId),
          { result: taskForm.querySelector("input").value, round: Number(taskForm.dataset.round) },
        ));
        draft.drop();
        reload("已记录");
      } catch (err) {
        showToast(taskForm.nextElementSibling, err.message, true);
      }
    });
  });

  const backForm = document.getElementById("rp-back-form");
  if (backForm) {
    backForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const step = document.getElementById("rp-back-step");
      const chosen = step.options[step.selectedIndex];
      const sure = await confirm({
        title: "退回到“" + chosen.text + "”",
        lead: "之后的步骤都要重做。" + (chosen.dataset.note || ""),
        confirmText: "退回到这一步",
      });
      if (!sure) return;
      try {
        await busy(e.submitter, () => postJson("/api/orders/" + encodeURIComponent(backForm.dataset.orderId) + "/send-back", {
          step: step.value,
        }));
        reload("已退回到“" + chosen.text + "”");
      } catch (err) {
        showToast(document.getElementById("rp-back-toast"), err.message, true);
      }
    });
  }

  document.querySelectorAll(".rp-decision-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await busy(btn, () => postJson("/api/decisions/" + encodeURIComponent(btn.dataset.decisionId) + "/answer", {
          choice: btn.dataset.choice,
        }));
        reload("已记录你的判断");
      } catch (err) {
        showToast(document.getElementById("rp-detail-toast"), err.message, true);
      }
    });
  });

  document.querySelectorAll(".rp-judge-form").forEach((form) => {
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await busy(e.submitter, () => postJson("/api/settings/judges", {
          judge_id: form.dataset.judgeId,
          mode: form.querySelector('select[name="mode"]').value,
        }));
        reload("已保存");
      } catch (err) {
        showToast(document.getElementById("rp-judge-toast"), err.message, true);
      }
    });
  });

  document.querySelectorAll(".rp-start-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const toast = document.getElementById("rp-detail-toast");
      try {
        await busy(btn, () => postJson("/api/orders/" + encodeURIComponent(btn.dataset.orderId) + "/start", {}));
        window.location.reload();
      } catch (err) {
        showToast(toast, err.message, true);
      }
    });
  });

  // Running stages refresh themselves so the page follows the executor. What the person folded open or
  // shut stays so; the rest is as the server says, because the next stage may open something else.
  const FOLDS = "rp-folds:" + window.location.pathname;
  const folds = [...document.querySelectorAll("details")].map((el) => {
    const step = el.closest("li") ? el.closest("li").querySelector(".nm").textContent : "";
    return { el, key: step + "|" + el.querySelector("summary").firstChild.textContent.trim(), start: el.open };
  });
  try {
    const kept = JSON.parse(sessionStorage.getItem(FOLDS) || "{}");
    sessionStorage.removeItem(FOLDS);
    folds.forEach(({ el, key }) => { if (key in kept) el.open = kept[key]; });
  } catch (_e) { /* no storage: as the server says */ }
  const running = document.querySelector("[data-rp-running='1']");
  if (running) {
    window.setTimeout(() => {
      const changed = folds.filter(({ el, start }) => el.open !== start).map(({ el, key }) => [key, el.open]);
      try {
        sessionStorage.setItem(FOLDS, JSON.stringify(Object.fromEntries(changed)));
      } catch (_e) { /* no storage */ }
      window.location.reload();
    }, 5000);
  }

  const confirmInput = document.getElementById("rp-confirm-version");
  if (confirmInput) {
    // The version name is typed by hand, not pasted: the point is that the approver reads it.
    confirmInput.addEventListener("paste", (e) => e.preventDefault());
    confirmInput.addEventListener("drop", (e) => e.preventDefault());
    const expected = document.querySelector("#rp-approval-card .rp-approve-btn").dataset.versionName;
    confirmInput.addEventListener("input", () => {
      const typed = confirmInput.value.trim();
      const off = typed !== "" && !expected.startsWith(typed);
      confirmInput.parentElement.classList.toggle("is-invalid", off);
      showToast(document.getElementById("rp-approve-toast"), off ? "和版本号不一致" : "", off || undefined);
    });
  }

  document.querySelectorAll(".rp-approve-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const orderId = btn.dataset.orderId;
      const expected = btn.dataset.versionName || "";
      const inputEl = document.getElementById("rp-confirm-version");
      const toast = document.getElementById("rp-approve-toast") || document.getElementById("rp-list-toast");
      let confirmVal = inputEl ? inputEl.value.trim() : "";
      if (inputEl && !confirmVal) {
        showToast(toast, "请照着输入完整版本号", true);
        inputEl.focus();
        return;
      }
      if (!confirmVal) {
        confirmVal = await confirm({
          title: "放行发布",
          lead: "放行后会推送到制品库，不能撤回。还没有核对内容的，请先打开这张单。",
          confirmText: "放行发布",
          requireText: expected,
        });
      }
      if (!confirmVal) return;
      const reasonEl = document.getElementById("rp-approve-reason");
      const reason = reasonEl ? reasonEl.value.trim() : "";
      if (reasonEl && !reason) {
        showToast(toast, "自己放行必须填写原因", true);
        return;
      }
      try {
        await busy(btn, () => postJson("/api/orders/" + encodeURIComponent(orderId) + "/approve", {
          confirm_version_name: confirmVal,
          reason: reason,
          seen: btn.dataset.seen || "",
        }));
        reload("已放行，正在推送");
      } catch (err) {
        showToast(toast, err.message, true);
      }
    });
  });

  const twoPersonForm = document.getElementById("rp-two-person-form");
  if (twoPersonForm) {
    twoPersonForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const toast = document.getElementById("rp-two-person-toast");
      const enabled = twoPersonForm.dataset.next === "on";
      const reasonEl = document.getElementById("rp-two-person-reason");
      try {
        await busy(e.submitter, () => postJson("/api/settings/approval", {
          two_person_required: enabled,
          reason: reasonEl ? reasonEl.value.trim() : "",
        }));
        reload(enabled ? "已开启双人放行" : "已关闭双人放行");
      } catch (err) {
        showToast(toast, err.message, true);
      }
    });
  }

  const stopWaiting = document.getElementById("rp-stop-waiting");
  if (stopWaiting) {
    stopWaiting.addEventListener("click", async () => {
      try {
        await busy(stopWaiting, () => postJson("/api/orders/" + encodeURIComponent(stopWaiting.dataset.orderId) + "/stop-waiting", {}));
        reload("已停止排队，没有推送");
      } catch (err) {
        showToast(document.getElementById("rp-detail-toast"), err.message, true);
      }
    });
  }

  const cleanupForm = document.getElementById("rp-cleanup-form");
  if (cleanupForm) {
    const chosen = () => [...cleanupForm.querySelectorAll('input[name="order"]:checked')];
    const total = () => {
      const size = chosen().reduce((sum, el) => sum + Number(el.dataset.size), 0);
      const [unit, factor] = size >= 1024 ** 3 ? ["GB", 1024 ** 3] : ["MB", 1024 ** 2];
      if (size < 1024 ** 2) return Math.max(chosen().length ? 1 : 0, Math.round(size / 1024)) + " KB";
      return (size / factor).toFixed(1) + " " + unit;
    };
    const button = cleanupForm.querySelector('button[type="submit"]');
    const sum = () => {
      document.getElementById("rp-cleanup-sum").textContent = "选了 " + chosen().length + " 张单，共 " + total();
      button.disabled = !chosen().length;
    };
    cleanupForm.addEventListener("change", sum);
    sum();
    cleanupForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const sure = await confirm({
        title: "清理选中的",
        lead: "会删掉这 " + chosen().length + " 张单留在本机的产物和组好的包，共 " + total() + "，删了找不回来。单子和记录都保留，制品库里的版本不受影响。",
        confirmText: "清理选中的",
        danger: true,
      });
      if (!sure) return;
      try {
        const orders = chosen().map((el) => ({ order_id: el.value, size: Number(el.dataset.size) }));
        const done = await busy(button, () => postJson("/api/settings/cleanup", { orders }));
        reload(done.stayed.length ? "有文件正在使用，没有清理完：" + done.stayed.join("、") : "已清理");
      } catch (err) {
        showToast(cleanupForm.querySelector(".msg"), err.message, true);
      }
    });
  }

  document.querySelectorAll(".rp-cred-form").forEach((form) => {
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const system = form.dataset.system;
      const toast = form.querySelector(".msg");
      const username = form.querySelector('input[name="username"]').value.trim();
      const endpoint = form.querySelector('input[name="endpoint"]').value.trim();
      const secretInput = form.querySelector('input[name="secret"]');
      const secret = secretInput.value;
      const lastDay = form.querySelector('input[name="expires_on"]');
      if (!secret) {
        showToast(toast, "请输入新的凭据密钥（不会明文回显）", true);
        return;
      }
      try {
        await busy(e.submitter, () => postJson("/api/settings/credentials", {
          system, username, endpoint, secret, expires_on: lastDay ? lastDay.value.trim() : "",
        }));
        secretInput.value = "";
        reload("已加密保存");
      } catch (err) {
        showToast(toast, err.message, true);
      }
    });
  });
})();
