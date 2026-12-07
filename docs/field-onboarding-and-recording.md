# ReleasePilot 现场接入与浏览器选择器录制指南（P1-13）

本指南说明如何在**零代码修改**的前提下，将 ReleasePilot 接入真实内网资产平台、代码仓库、构建平台与 VersionRelay（R2 / R3 / R9）。

## 1. 外部配置文件清单（严禁提交回代码仓）

在目标主机外部目录（例如 `C:\ReleasePilot\site-config\`）维护以下 3 个站点 YAML 文件：

1. `site-selectors.yaml`：资产平台页面 CSS 选择器（以 `config/demo-selectors.yaml` 为模板）。
2. `site-build-labels.yaml`：构建平台表单标签与必填字段映射（以 `config/demo-build-labels.yaml` 为模板）。
3. `site-package-template.yaml`：发版产物目录结构与校验清单模板（以 `config/demo-package-template.yaml` 为模板）。

## 2. 资产平台 Playwright 只读采集与选择器录制

P1-05 采用 **Playwright Chromium 无头浏览器** 执行 JS 渲染后的页面采集，并在网络层强制启用 **R1 只读路由守卫**（仅放行 `GET` / `HEAD` / `OPTIONS` 以及登录路径的 `POST`）。

### 录制 / 定位步骤

1. 在离线安装目录的虚拟环境中打开 Playwright Inspector（仅浏览只读页面，勿点击任何修改或提交按钮）：
   ```powershell
   $env:PLAYWRIGHT_BROWSERS_PATH="C:\ReleasePilot\playwright-browsers"
   C:\ReleasePilot\venv\Scripts\python.exe -m playwright codegen http://127.0.0.1:9001/login
   ```
2. 依次记录登录表单（`login_form`、`username_input`、`password_input`、`submit_button`）、发版单列表（`release_list_table`、`order_link`、`next_page`）以及发版单详情表（`order_title`、`order_version`、`entries_table`、`entry_row` 及 6 个列选择器）。
3. 填入外部 `site-selectors.yaml`，使用脱敏测试账号验证列表分页、模块去重与冲突检测。

## 3. 页面改版故障恢复（PAGE_CHANGED）

当资产平台前端改版导致某选择器失效时：
1. 发版单自动暂停在 `NEEDS_ACTION`，`reason_code = PAGE_CHANGED`。
2. 服务端会在证据目录保存脱敏后的 **HTML 快照**（`page_changed_*.html`）与 **整页截图**（`page_changed_*.png`），界面仅返回文件名（R6 零绝对路径泄露）。
3. 运维/开发根据快照更新外部 `site-selectors.yaml` 中对应选择器，在工作台点击 **重试当前步骤** 即可恢复，无需重新编译或发版。

## 4. 现场上线前自检清单

- [ ] `GET /health` 返回 200，且服务默认绑定 `127.0.0.1`。
- [ ] 四大外部系统凭据已在 `/settings` 加密录入，检查日志与网页源码零明文泄露（R4）。
- [ ] 已创建 `operator`（日常操作）与 `approver`（审批放行）分离账号，确认 `operator` 无放行按钮且接口返回 403。
- [ ] 使用 `config/demo-selectors.yaml` 对本地 Fake 集群回归一次端到端演练确认环境完好。
