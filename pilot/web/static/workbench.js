(function () {
  "use strict";

  // CSRF token handed out at login (cookie readable by this page only); every write sends it back.
  function csrfToken() {
    const m = document.cookie.match(/(?:^|;\s*)rp_csrf=([^;]+)/);
    return m ? decodeURIComponent(m[1]) : "";
  }

  async function postJson(url, payload) {
    const resp = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken() },
      body: JSON.stringify(payload || {}),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.detail || data.message || "操作失败（HTTP " + resp.status + "）");
    }
    return data;
  }

  function showToast(el, msg, isError) {
    if (!el) return;
    el.textContent = msg;
    el.className = "toast " + (isError ? "error" : "ok");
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
        await postJson("/api/login", { username, password });
        window.location.reload();
      } catch (err) {
        showToast(toast, err.message, true);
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
        const order = await postJson("/api/orders", {
          version_name,
          plan: batch ? { batch } : {},
          letters: letters.length ? [...letters].filter((x) => x.checked).map((x) => x.value) : null,
        });
        showToast(toast, "已创建发版单：" + order.id, false);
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
      if (confirmText && !window.confirm(confirmText)) return;
      const toast = document.getElementById("rp-detail-toast");
      try {
        await postJson("/api/orders/" + encodeURIComponent(orderId) + "/action", {
          action,
          confirm: confirmText !== "",
          seen_attempt: btn.dataset.seenAttempt ? Number(btn.dataset.seenAttempt) : null,
        });
        window.location.reload();
      } catch (err) {
        showToast(toast, err.message, true);
      }
    });
  });

  document.querySelectorAll(".rp-attach-build-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const toast = document.getElementById("rp-detail-toast");
      const input = document.getElementById("rp-build-id");
      btn.disabled = true;
      try {
        await postJson("/api/orders/" + encodeURIComponent(btn.dataset.orderId) + "/attach-build", {
          build_id: input ? input.value : "",
        });
        window.location.reload();
      } catch (err) {
        btn.disabled = false;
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

  const manualForm = document.getElementById("rp-manual-form");
  if (manualForm) {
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
      button.disabled = true;
      try {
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
            await uploadFile(manualForm.dataset.orderId, file, (pct) =>
              showToast(toast, "正在上传 " + file.name + "：" + pct + "%", false), name);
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
          await uploadFile(manualForm.dataset.orderId, file, (pct) =>
            showToast(toast, "正在上传 " + file.name + "：" + pct + "%", false));
          if (!picker.multiple) data.file = file.name;
        }
        showToast(toast, "正在核对", false);
        await postJson("/api/orders/" + encodeURIComponent(manualForm.dataset.orderId) + "/manual-result", {
          step: manualForm.dataset.step,
          data,
        });
        window.location.reload();
      } catch (err) {
        button.disabled = false;
        showToast(toast, err.message, true);
      }
    });
  }

  document.querySelectorAll(".rp-task-form").forEach((taskForm) => {
    taskForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await postJson(
          "/api/orders/" + encodeURIComponent(taskForm.dataset.orderId) +
            "/tasks/" + encodeURIComponent(taskForm.dataset.taskId),
          { result: taskForm.querySelector("input").value },
        );
        window.location.reload();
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
      const question = "退回到“" + chosen.text + "”，之后的步骤都要重做。" + (chosen.dataset.note || "") + "确定吗？";
      if (!window.confirm(question)) return;
      try {
        await postJson("/api/orders/" + encodeURIComponent(backForm.dataset.orderId) + "/send-back", {
          step: step.value,
        });
        window.location.reload();
      } catch (err) {
        showToast(document.getElementById("rp-back-toast"), err.message, true);
      }
    });
  }

  document.querySelectorAll(".rp-decision-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await postJson("/api/decisions/" + encodeURIComponent(btn.dataset.decisionId) + "/answer", {
          choice: btn.dataset.choice,
        });
        window.location.reload();
      } catch (err) {
        showToast(document.getElementById("rp-detail-toast"), err.message, true);
      }
    });
  });

  document.querySelectorAll(".rp-judge-form").forEach((form) => {
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await postJson("/api/settings/judges", {
          judge_id: form.dataset.judgeId,
          mode: form.querySelector('select[name="mode"]').value,
        });
        window.location.reload();
      } catch (err) {
        showToast(document.getElementById("rp-judge-toast"), err.message, true);
      }
    });
  });

  document.querySelectorAll(".rp-start-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const toast = document.getElementById("rp-detail-toast");
      btn.disabled = true;
      try {
        await postJson("/api/orders/" + encodeURIComponent(btn.dataset.orderId) + "/start", {});
        window.location.reload();
      } catch (err) {
        btn.disabled = false;
        showToast(toast, err.message, true);
      }
    });
  });

  // Running stages refresh themselves so the page follows the executor.
  const running = document.querySelector("[data-rp-running='1']");
  if (running) {
    window.setTimeout(() => window.location.reload(), 5000);
  }

  const confirmInput = document.getElementById("rp-confirm-version");
  if (confirmInput) {
    // The version name is typed by hand, not pasted: the point is that the approver reads it.
    confirmInput.addEventListener("paste", (e) => e.preventDefault());
    confirmInput.addEventListener("drop", (e) => e.preventDefault());
  }

  document.querySelectorAll(".rp-approve-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const orderId = btn.dataset.orderId;
      const expected = btn.dataset.versionName || "";
      const inputEl = document.getElementById("rp-confirm-version");
      let confirmVal = inputEl ? inputEl.value.trim() : "";
      if (!confirmVal) {
        confirmVal = (window.prompt("二次确认：请输入完整版本号以放行发布\n" + expected) || "").trim();
      }
      if (!confirmVal) return;
      const toast = document.getElementById("rp-detail-toast") || document.getElementById("rp-create-toast");
      const reasonEl = document.getElementById("rp-approve-reason");
      const reason = reasonEl ? reasonEl.value.trim() : "";
      if (reasonEl && !reason) {
        showToast(toast, "自己放行必须填写原因", true);
        return;
      }
      try {
        await postJson("/api/orders/" + encodeURIComponent(orderId) + "/approve", {
          confirm_version_name: confirmVal,
          reason: reason,
          seen: btn.dataset.seen || "",
        });
        window.location.reload();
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
        await postJson("/api/settings/approval", {
          two_person_required: enabled,
          reason: reasonEl ? reasonEl.value.trim() : "",
        });
        window.location.reload();
      } catch (err) {
        showToast(toast, err.message, true);
      }
    });
  }

  document.querySelectorAll(".rp-cred-form").forEach((form) => {
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const system = form.dataset.system;
      const toast = document.getElementById("rp-cred-toast");
      const username = form.querySelector('input[name="username"]').value.trim();
      const endpoint = form.querySelector('input[name="endpoint"]').value.trim();
      const secretInput = form.querySelector('input[name="secret"]');
      const secret = secretInput.value;
      if (!secret) {
        showToast(toast, "请输入新的凭据密钥（不会明文回显）", true);
        return;
      }
      try {
        await postJson("/api/settings/credentials", { system, username, endpoint, secret });
        secretInput.value = "";
        showToast(toast, "已加密保存 " + system + " 凭据", false);
        window.location.reload();
      } catch (err) {
        showToast(toast, err.message, true);
      }
    });
  });
})();
