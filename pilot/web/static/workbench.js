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
      if (!version_name) {
        showToast(toast, "请输入目标版本号", true);
        return;
      }
      try {
        const order = await postJson("/api/orders", { version_name });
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
        });
        window.location.reload();
      } catch (err) {
        showToast(toast, err.message, true);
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
      try {
        await postJson("/api/orders/" + encodeURIComponent(orderId) + "/approve", {
          confirm_version_name: confirmVal,
        });
        window.location.reload();
      } catch (err) {
        showToast(toast, err.message, true);
      }
    });
  });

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
